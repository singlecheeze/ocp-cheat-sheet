// Adapted for the OpenShift lab: verify the live RC queue pair uses the intended
// mlx5 RoCEv2 VF on both endpoints and flush the listen marker for orchestration.
// rdma_write_demo.cpp
//
// One-sided RDMA_WRITE demo over librdmacm (the RDMA connection manager) and
// libibverbs (the verbs API), in C++23. Run between two hosts with RDMA-capable
// NICs; a software RoCE (rxe) device works fine.
//
// The point of a one-sided RDMA_WRITE: the client places data directly into the
// server's registered memory. The server's CPU never touches the bytes in
// flight; it only learns, after the fact, that they arrived. That is the
// opposite of a socket read, where the receiving CPU must call recv() to move
// bytes out of the kernel into user memory.
//
// The benchmark streams a configurable payload in receiver-verified windows.
//
// Guest-only build (needs libibverbs-devel and librdmacm-devel, which are not
// repo dependencies and are not wired into the repo's CMake/Conan build):
//
//   make                       # see ../Makefile
//   ./rdma_write_demo server <bind-ip>
//   ./rdma_write_demo client <server-ip>
//
// The pure fill/verify logic lives in cpp/include/ch13/rdma_pattern.hpp and is
// tested on the host with no VM (cpp/tests/rdma_pattern_test.cpp).
//
// Same-endianness hosts only: the address, rkey, and length exchanged in the
// connection's private data are sent in host byte order. Fine for two Linux
// x86_64 guests, not portable beyond that.

#include <infiniband/verbs.h>
#include <infiniband/mlx5dv.h>
#include <rdma/rdma_cma.h>

#include <algorithm>
#include <charconv>
#include <net/if.h>
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <format>
#include <iostream>
#include <memory>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include "ch13/rdma_pattern.hpp"
#include "stream_bench.hpp"

namespace {

constexpr const char* kRdmaPort = "7471";
constexpr std::size_t kBufLen = 4096;
constexpr std::size_t kDoneMsgLen = 16;
constexpr int kCmTimeoutMs = 2000;

// Carried in the connection's private data (rdma_accept -> the client's
// ESTABLISHED event) so the client learns where it may write and under what
// rkey. This is the whole rkey-exchange step: without it the client has no way
// to address the server's memory at all.
struct remote_buf_info {
  std::uint64_t addr;
  std::uint32_t rkey;
  std::uint32_t length;
};

[[noreturn]] void fail(std::string_view what) {
  throw std::runtime_error(std::format("{}: {}", what, std::strerror(errno)));
}

// RAII wrappers. unique_ptr with a stateless deleter calling the matching
// rdma-core destroy/free. Declaration order in each role function is chosen so
// reverse-order destruction tears verbs objects down safely (QP before PD/CQ,
// MRs before PD, buffers after their MRs).
template <auto DestroyFn>
struct verbs_deleter {
  template <typename T>
  void operator()(T* ptr) const noexcept {
    DestroyFn(ptr);
  }
};

using channel_ptr =
    std::unique_ptr<rdma_event_channel, verbs_deleter<rdma_destroy_event_channel>>;
using id_ptr = std::unique_ptr<rdma_cm_id, verbs_deleter<rdma_destroy_id>>;
using pd_ptr = std::unique_ptr<ibv_pd, verbs_deleter<ibv_dealloc_pd>>;
using cq_ptr = std::unique_ptr<ibv_cq, verbs_deleter<ibv_destroy_cq>>;
using mr_ptr = std::unique_ptr<ibv_mr, verbs_deleter<ibv_dereg_mr>>;

// A queue pair is created against a cm_id and destroyed through it, so it rides
// along with the id rather than owning its own handle.
struct qp_guard {
  rdma_cm_id* id = nullptr;
  qp_guard() = default;
  explicit qp_guard(rdma_cm_id* owner) : id(owner) {}
  qp_guard(const qp_guard&) = delete;
  qp_guard& operator=(const qp_guard&) = delete;
  qp_guard(qp_guard&& other) noexcept : id(other.id) { other.id = nullptr; }
  qp_guard& operator=(qp_guard&&) = delete;
  ~qp_guard() {
    if (id != nullptr && id->qp != nullptr) {
      rdma_destroy_qp(id);
    }
  }
};

struct cm_event {
  rdma_cm_id* id = nullptr;               // set for CONNECT_REQUEST
  std::array<std::byte, 64> priv{};       // a copy of the event's private data
  std::size_t priv_len = 0;
};

// Block for the next CM event, confirm it is the one expected, and copy out the
// new cm_id and private data before acking (the ack frees the event's backing
// memory, private data included).
cm_event wait_for_event(rdma_event_channel* channel, rdma_cm_event_type expected) {
  rdma_cm_event* event = nullptr;
  if (rdma_get_cm_event(channel, &event) != 0) {
    fail("rdma_get_cm_event");
  }
  cm_event out;
  const rdma_cm_event_type got = event->event;
  if (got == expected) {
    out.id = event->id;
    const std::size_t n = std::min<std::size_t>(event->param.conn.private_data_len,
                                                out.priv.size());
    if (n > 0 && event->param.conn.private_data != nullptr) {
      std::memcpy(out.priv.data(), event->param.conn.private_data, n);
      out.priv_len = n;
    }
  }
  rdma_ack_cm_event(event);
  if (got != expected) {
    throw std::runtime_error(std::format("unexpected cm event: got {}, wanted {}",
                                         rdma_event_str(got), rdma_event_str(expected)));
  }
  return out;
}

ibv_qp_init_attr default_qp_attr(ibv_cq* cq) {
  ibv_qp_init_attr attr{};
  attr.send_cq = cq;
  attr.recv_cq = cq;
  attr.qp_type = IBV_QPT_RC;
  attr.cap.max_send_wr = 4;
  attr.cap.max_recv_wr = 4;
  attr.cap.max_send_sge = 1;
  attr.cap.max_recv_sge = 1;
  return attr;
}

// Busy-poll one completion and insist it succeeded. rxe has no completion
// channel wired here, so a spin is the simplest correct wait.
std::uint64_t poll_one(ibv_cq* cq, std::string_view what) {
  ibv_wc wc{};
  int n = 0;
  while ((n = ibv_poll_cq(cq, 1, &wc)) == 0) {
  }
  if (n < 0) {
    throw std::runtime_error(std::format("{}: ibv_poll_cq failed", what));
  }
  if (wc.status != IBV_WC_SUCCESS) {
    throw std::runtime_error(
        std::format("{}: completion failed: {}", what, ibv_wc_status_str(wc.status)));
  }
  return wc.wr_id;
}

// Query the established queue pair, so an unused RoCEv2 GID elsewhere
// in the guest cannot satisfy the test.
void verify_path(rdma_cm_id* id) {
  ibv_qp_attr attr{};
  ibv_qp_init_attr init{};
  if (ibv_query_qp(id->qp, &attr, IBV_QP_AV, &init) != 0 || !attr.ah_attr.is_global) {
    throw std::runtime_error("unable to query global address vector on the live QP");
  }
  const auto index = attr.ah_attr.grh.sgid_index;
  ibv_gid_entry entry{};
  if (ibv_query_gid_ex(id->verbs, id->port_num, index, &entry, 0) != 0) {
    throw std::runtime_error("unable to query GID entry for the live QP");
  }
  char netdev[IF_NAMESIZE]{};
  const char* hca = ibv_get_device_name(id->verbs->device);
  if (!mlx5dv_is_supported(id->verbs->device)) {
    throw std::runtime_error(std::format("RDMA device {} does not use the mlx5 provider", hca));
  }
  if (entry.gid_type != IBV_GID_TYPE_ROCE_V2) {
    throw std::runtime_error(std::format("{} port {} GID index {} has type {}, expected RoCEv2",
                                         hca, id->port_num, index, entry.gid_type));
  }
  if (!if_indextoname(entry.ndev_ifindex, netdev)) {
    fail("unable to resolve live QP GID netdev");
  }
  std::cout << std::format("PATH hca={} provider=mlx5 port={} sgid_index={} type=RoCEv2 netdev={}\n",
                            hca, id->port_num, index, netdev) << std::flush;
}

// A zero-byte SEND on the data QP marks a completed window or acknowledges
// successful verification. Separate completion queues distinguish concurrent
// send and receive completions regardless of which arrives first.
void post_signal_receive(ibv_qp* qp) {
  ibv_recv_wr wr{}, *bad = nullptr;
  if (ibv_post_recv(qp, &wr, &bad) != 0) fail("post signal receive");
}

void send_signal(ibv_qp* qp, ibv_cq* send_cq) {
  ibv_send_wr wr{}, *bad = nullptr;
  wr.opcode = IBV_WR_SEND;
  wr.send_flags = IBV_SEND_SIGNALED;
  if (ibv_post_send(qp, &wr, &bad) != 0) fail("post signal send");
  poll_one(send_cq, "signal send");
}

void stream_client(ibv_qp* qp, ibv_cq* tx, ibv_cq* rx, ibv_mr* mr,
                   std::span<std::byte> buffer, const remote_buf_info& remote, const bench::Options& options) {
  ibv_sge sge{};
  sge.lkey = mr->lkey;
  ibv_send_wr wr{}, *bad = nullptr;
  wr.opcode = IBV_WR_RDMA_WRITE;
  wr.send_flags = IBV_SEND_SIGNALED;
  wr.sg_list = &sge;
  wr.num_sge = 1;
  wr.wr.rdma.rkey = remote.rkey;
  auto post = [&](std::size_t off, std::size_t len, std::uint64_t id) {
    wr.wr_id = id;
    sge.addr = reinterpret_cast<std::uintptr_t>(buffer.data() + off);
    sge.length = static_cast<std::uint32_t>(len);
    wr.wr.rdma.remote_addr = remote.addr + off;
    const auto start = bench::Clock::now();
    if (ibv_post_send(qp, &wr, &bad) != 0) fail("post benchmark write");
    return start;
  };
  auto finish = [&] {
    post_signal_receive(qp);
    send_signal(qp, tx);
    poll_one(rx, "verified window acknowledgement");
  };
  const auto result = bench::transmit(options, buffer, post, [&] { return poll_one(tx, "benchmark write"); }, finish);
  std::cout << std::format("BENCH bytes={} writes={} chunk_bytes={} depth={} peak={} "
                           "p50_us={:.3f} p99_us={:.3f} p99_9_us={:.3f} active_ns={} elapsed_ns={}\n",
      options.payload, result.writes, options.chunk, options.depth, result.peak,
      result.percentile_us(500), result.percentile_us(990), result.percentile_us(999),
      std::chrono::duration_cast<std::chrono::nanoseconds>(result.active).count(),
      std::chrono::duration_cast<std::chrono::nanoseconds>(result.elapsed).count()) << std::flush;
}

void run_server(const char* bind_ip, bool benchmark, const bench::Options& options) {
  channel_ptr channel{rdma_create_event_channel()};
  if (!channel) {
    fail("rdma_create_event_channel");
  }

  rdma_cm_id* raw_listen = nullptr;
  if (rdma_create_id(channel.get(), &raw_listen, nullptr, RDMA_PS_TCP) != 0) {
    fail("rdma_create_id");
  }
  id_ptr listen_id{raw_listen};

  rdma_addrinfo hints{};
  hints.ai_flags = RAI_PASSIVE;
  hints.ai_port_space = RDMA_PS_TCP;
  rdma_addrinfo* res = nullptr;
  if (rdma_getaddrinfo(bind_ip, kRdmaPort, &hints, &res) != 0) {
    fail(std::format("rdma_getaddrinfo({})", bind_ip).c_str());
  }
  const int bind_rc = rdma_bind_addr(listen_id.get(), res->ai_src_addr);
  rdma_freeaddrinfo(res);
  if (bind_rc != 0) {
    fail("rdma_bind_addr");
  }
  if (rdma_listen(listen_id.get(), 1) != 0) {
    fail("rdma_listen");
  }
  std::cout << std::format("server: listening on {}:{}\n", bind_ip, kRdmaPort) << std::flush;

  // A fresh cm_id for this one connection, bound to whatever device the client
  // reached us through. Every verbs object below is created against conn's
  // context, not the listener's.
  id_ptr conn{wait_for_event(channel.get(), RDMA_CM_EVENT_CONNECT_REQUEST).id};

  pd_ptr pd{ibv_alloc_pd(conn->verbs)};
  if (!pd) {
    fail("ibv_alloc_pd");
  }
  cq_ptr cq{ibv_create_cq(conn->verbs, 8, nullptr, nullptr, 0)};
  if (!cq) {
    fail("ibv_create_cq");
  }

  std::vector<std::byte> data_buf(benchmark ? options.window() : kBufLen, std::byte{0});
  std::vector<std::byte> msg_buf(kDoneMsgLen, std::byte{0});

  // The registration step. LOCAL_WRITE lets the local QP write into the buffer
  // (needed for the recv below). REMOTE_WRITE is what lets the client's
  // RDMA_WRITE land here directly, bypassing this process; without it the NIC
  // rejects the write.
  mr_ptr data_mr{ibv_reg_mr(pd.get(), data_buf.data(), data_buf.size(),
                            IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE)};
  if (!data_mr) {
    fail("ibv_reg_mr(data)");
  }
  mr_ptr msg_mr{ibv_reg_mr(pd.get(), msg_buf.data(), msg_buf.size(),
                           IBV_ACCESS_LOCAL_WRITE)};
  if (!msg_mr) {
    fail("ibv_reg_mr(msg)");
  }

  ibv_qp_init_attr qp_attr = default_qp_attr(cq.get());
  cq_ptr receive_cq;
  if (benchmark) {
    receive_cq.reset(ibv_create_cq(conn->verbs, 8, nullptr, nullptr, 0));
    if (!receive_cq) fail("create benchmark receive CQ");
    qp_attr.recv_cq = receive_cq.get();
  }
  if (rdma_create_qp(conn.get(), pd.get(), &qp_attr) != 0) {
    fail("rdma_create_qp");
  }
  qp_guard qp{conn.get()};

  // Post the recv for the client's "done" message before accepting: the client
  // may send it the moment the connection is up, and a recv must already be
  // queued or the message has nowhere to land.
  if (benchmark) {
    post_signal_receive(conn->qp);
  } else {
    ibv_sge sge{};
    sge.addr = reinterpret_cast<std::uintptr_t>(msg_buf.data());
    sge.length = static_cast<std::uint32_t>(msg_buf.size());
    sge.lkey = msg_mr->lkey;
    ibv_recv_wr wr{};
    wr.wr_id = 1;
    wr.sg_list = &sge;
    wr.num_sge = 1;
    ibv_recv_wr* bad = nullptr;
    if (ibv_post_recv(conn->qp, &wr, &bad) != 0) {
      fail("ibv_post_recv");
    }
  }

  // The rkey exchange rides on the accept's private data: tell the client where
  // to write and under what rkey, with no extra round trip.
  remote_buf_info info{};
  info.addr = reinterpret_cast<std::uint64_t>(data_buf.data());
  info.rkey = data_mr->rkey;
  info.length = static_cast<std::uint32_t>(data_buf.size());
  rdma_conn_param conn_param{};
  conn_param.private_data = &info;
  conn_param.private_data_len = sizeof(info);
  conn_param.responder_resources = 1;
  conn_param.initiator_depth = 1;
  conn_param.rnr_retry_count = 7;
  if (rdma_accept(conn.get(), &conn_param) != 0) {
    fail("rdma_accept");
  }
  wait_for_event(channel.get(), RDMA_CM_EVENT_ESTABLISHED);
  verify_path(conn.get());
  std::cout << std::format("server: established, buffer exposed with rkey 0x{:x}\n",
                           data_mr->rkey);

  // Block until the client's RDMA_WRITE has landed. We learn this from the
  // completion of the recv posted above, not by polling our own memory. The
  // client issues the RDMA_WRITE and then a SEND on the same queue pair; RC
  // ordering guarantees the write's payload is in place before that SEND is
  // delivered. This CPU never touches the data in transit, only its arrival.
  if (benchmark) {
    bench::receive(options, data_buf, [&] { poll_one(receive_cq.get(), "window ready"); },
        [&](bool another) {
          if (another) post_signal_receive(conn->qp);
          send_signal(conn->qp, cq.get());
        });
    std::cout << std::format("RDMA WRITE verified: {} bytes matched\n", options.payload) << std::flush;
    wait_for_event(channel.get(), RDMA_CM_EVENT_DISCONNECTED);
    rdma_disconnect(conn.get());
    return;
  }
  poll_one(cq.get(), "recv");
  std::cout << "server: done signal received, verifying buffer contents\n";

  const std::size_t matched = ch13::verify_pattern(data_buf);
  if (matched != data_buf.size()) {
    throw std::runtime_error(
        std::format("RDMA WRITE mismatch: first bad byte at offset {}", matched));
  }
  std::cout << std::format("RDMA WRITE verified: {} bytes matched\n", matched);

  rdma_disconnect(conn.get());
  try {
    wait_for_event(channel.get(), RDMA_CM_EVENT_DISCONNECTED);
  } catch (const std::exception&) {
    std::cerr << "server: warning, did not observe a clean disconnect\n";
  }
}

void run_client(const char* server_ip, bool benchmark, const bench::Options& options) {
  channel_ptr channel{rdma_create_event_channel()};
  if (!channel) {
    fail("rdma_create_event_channel");
  }

  rdma_cm_id* raw_id = nullptr;
  if (rdma_create_id(channel.get(), &raw_id, nullptr, RDMA_PS_TCP) != 0) {
    fail("rdma_create_id");
  }
  id_ptr id{raw_id};

  rdma_addrinfo hints{};
  hints.ai_port_space = RDMA_PS_TCP;
  rdma_addrinfo* res = nullptr;
  if (rdma_getaddrinfo(server_ip, kRdmaPort, &hints, &res) != 0) {
    fail(std::format("rdma_getaddrinfo({})", server_ip).c_str());
  }
  const int resolve_rc = rdma_resolve_addr(id.get(), nullptr, res->ai_dst_addr, kCmTimeoutMs);
  rdma_freeaddrinfo(res);
  if (resolve_rc != 0) {
    fail("rdma_resolve_addr");
  }
  wait_for_event(channel.get(), RDMA_CM_EVENT_ADDR_RESOLVED);
  if (rdma_resolve_route(id.get(), kCmTimeoutMs) != 0) {
    fail("rdma_resolve_route");
  }
  wait_for_event(channel.get(), RDMA_CM_EVENT_ROUTE_RESOLVED);

  pd_ptr pd{ibv_alloc_pd(id->verbs)};
  if (!pd) {
    fail("ibv_alloc_pd");
  }
  cq_ptr cq{ibv_create_cq(id->verbs, std::max<int>(8, options.depth), nullptr, nullptr, 0)};
  if (!cq) {
    fail("ibv_create_cq");
  }

  std::vector<std::byte> data_buf(benchmark ? options.window() : kBufLen);
  ch13::fill_pattern(data_buf);
  std::vector<std::byte> msg_buf(kDoneMsgLen, std::byte{0});
  constexpr std::string_view done = "done";
  std::memcpy(msg_buf.data(), done.data(), done.size());

  // Only LOCAL_WRITE: this buffer is the source of an RDMA_WRITE, never a remote
  // target, so it needs no REMOTE_* flag.
  mr_ptr data_mr{ibv_reg_mr(pd.get(), data_buf.data(), data_buf.size(),
                            IBV_ACCESS_LOCAL_WRITE)};
  if (!data_mr) {
    fail("ibv_reg_mr(data)");
  }
  mr_ptr msg_mr{ibv_reg_mr(pd.get(), msg_buf.data(), msg_buf.size(),
                           IBV_ACCESS_LOCAL_WRITE)};
  if (!msg_mr) {
    fail("ibv_reg_mr(msg)");
  }

  ibv_qp_init_attr qp_attr = default_qp_attr(cq.get());
  cq_ptr receive_cq;
  if (benchmark) {
    receive_cq.reset(ibv_create_cq(id->verbs, std::max<int>(8, options.depth), nullptr, nullptr, 0));
    if (!receive_cq) fail("create benchmark receive CQ");
    qp_attr.recv_cq = receive_cq.get();
  }
  if (benchmark) qp_attr.cap.max_send_wr = std::max<std::size_t>(4, options.depth);
  if (rdma_create_qp(id.get(), pd.get(), &qp_attr) != 0) {
    fail("rdma_create_qp");
  }
  qp_guard qp{id.get()};

  rdma_conn_param conn_param{};
  conn_param.responder_resources = 1;
  conn_param.initiator_depth = 1;
  conn_param.retry_count = 7;
  conn_param.rnr_retry_count = 7;
  if (rdma_connect(id.get(), &conn_param) != 0) {
    fail("rdma_connect");
  }

  // Pull the server's buffer address and rkey out of the ESTABLISHED event's
  // private data. From here the client can address the server's memory directly.
  const cm_event established = wait_for_event(channel.get(), RDMA_CM_EVENT_ESTABLISHED);
  verify_path(id.get());
  remote_buf_info remote{};
  if (established.priv_len < sizeof(remote)) {
    throw std::runtime_error("client: server sent no buffer info in private data");
  }
  std::memcpy(&remote, established.priv.data(), sizeof(remote));
  if (remote.length != data_buf.size()) {
    throw std::runtime_error(
        std::format("client: remote buffer size mismatch ({} versus {})", remote.length, data_buf.size()));
  }
  std::cout << std::format("client: connected, remote buffer rkey 0x{:x}\n", remote.rkey);

  if (benchmark) {
    stream_client(id->qp, cq.get(), receive_cq.get(), data_mr.get(), data_buf, remote, options);
    rdma_disconnect(id.get());
    wait_for_event(channel.get(), RDMA_CM_EVENT_DISCONNECTED);
    return;
  }

  // The one-sided write: the whole point of the demo. The server's CPU does
  // nothing while this completes. opcode IBV_WR_RDMA_WRITE places data_buf's
  // contents directly into the server's registered memory at remote.addr,
  // authorized by remote.rkey. No request/response round trip, no remote recv.
  {
    ibv_sge sge{};
    sge.addr = reinterpret_cast<std::uintptr_t>(data_buf.data());
    sge.length = static_cast<std::uint32_t>(data_buf.size());
    sge.lkey = data_mr->lkey;
    ibv_send_wr wr{};
    wr.wr_id = 1;
    wr.sg_list = &sge;
    wr.num_sge = 1;
    wr.opcode = IBV_WR_RDMA_WRITE;
    wr.send_flags = IBV_SEND_SIGNALED;
    wr.wr.rdma.remote_addr = remote.addr;
    wr.wr.rdma.rkey = remote.rkey;
    ibv_send_wr* bad = nullptr;
    if (ibv_post_send(id->qp, &wr, &bad) != 0) {
      fail("ibv_post_send(RDMA_WRITE)");
    }
    poll_one(cq.get(), "RDMA_WRITE");
  }
  std::cout << "client: RDMA_WRITE completed locally, sending done signal\n";

  // A plain SEND after the write on the same QP. RC ordering guarantees the
  // server's matching recv will not complete until the write's data is already
  // in place, so the server treats the recv's arrival as proof the write landed.
  {
    ibv_sge sge{};
    sge.addr = reinterpret_cast<std::uintptr_t>(msg_buf.data());
    sge.length = static_cast<std::uint32_t>(msg_buf.size());
    sge.lkey = msg_mr->lkey;
    ibv_send_wr wr{};
    wr.wr_id = 2;
    wr.sg_list = &sge;
    wr.num_sge = 1;
    wr.opcode = IBV_WR_SEND;
    wr.send_flags = IBV_SEND_SIGNALED;
    ibv_send_wr* bad = nullptr;
    if (ibv_post_send(id->qp, &wr, &bad) != 0) {
      fail("ibv_post_send(SEND)");
    }
    poll_one(cq.get(), "SEND");
  }

  rdma_disconnect(id.get());
  try {
    wait_for_event(channel.get(), RDMA_CM_EVENT_DISCONNECTED);
  } catch (const std::exception&) {
    std::cerr << "client: warning, did not observe a clean disconnect\n";
  }
}

}  // namespace

int main(int argc, char** argv) {
  const std::vector<std::string_view> args(argv, argv + argc);
  const bool benchmark = (args.size() == 4 || args.size() == 7) && args[3] == "--benchmark";
  if (args.size() != 3 && !benchmark) {
    std::cerr << std::format("usage:\n  {0} server <bind-ip>\n  {0} client <server-ip>\n",
                             args.empty() ? "rdma_write_demo" : args[0]);
    return 1;
  }
  try {
    bench::Options options;
    if (args.size() == 7) {
      auto number = [](std::string_view token) {
        std::uint64_t value{};
        auto [end, ec] = std::from_chars(token.data(), token.data() + token.size(), value);
        if (ec != std::errc{} || end != token.data() + token.size())
          throw std::invalid_argument("expected a positive integer");
        return value;
      };
      options = {number(args[4]), number(args[5]), number(args[6])};
      options.validate();
    }
    if (args[1] == "server") {
      run_server(std::string(args[2]).c_str(), benchmark, options);
      return 0;
    }
    if (args[1] == "client") {
      run_client(std::string(args[2]).c_str(), benchmark, options);
      return 0;
    }
  } catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
  std::cerr << std::format("unknown role '{}'\n", args[1]);
  return 1;
}
