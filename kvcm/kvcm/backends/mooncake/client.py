"""StoreClient：mooncake 存储客户端（双通道）。

- 控制类操作走 Python 绑定（store_py）：copy / exist / remove / 任务查询
- 查询/观测走 HTTP 管理端点（AdminClient，见 topology.py 的 seg 名单与
  后续零副作用核验）

在 master 眼里本进程必然是一个 client：绑定 setup 即注册 UUID 并起心
跳——任务校验「谁发起谁完结」、副本绑段所在 client 的存活、下线清理
都按这个身份走。是否持有存储由 global_segment_size 决定（控制面 = 0，
纯控制身份）。

引擎不发起、也不协调复制：copy 由本进程发起、master 协调；但数据面传
输的执行者是源/目标 seg 所在 client——源侧通常就是源引擎进程内的
store client（它必须在线，否则 master 派不了源任务）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

DEFAULT_ASCEND_LOCAL_COMM_RES_DIR = "/etc/hixlep"
_OPENSSL_PRELOAD_PATHS = (
    "/usr/lib64/libcrypto.so.3",
    "/usr/lib64/libssl.so.3",
)


def _preload_openssl_globally(
    paths: Sequence[str] = _OPENSSL_PRELOAD_PATHS,
) -> list[str]:
    """Best-effort 以 RTLD_GLOBAL 预加载系统 OpenSSL 3 动态库。

    Ascend A5 在 torch/torch_npu 之后导入 mooncake.store 会因 libldap.so.2
    找不到 EVP_md2@OPENSSL_3.0.0 报错（全局 LD_PRELOAD 又会破坏 conda Python
    的 ssl 模块）；对齐 DeepInfer prefix_cache_worker_hook.py，在导入
    mooncake.store 前按 RTLD_GLOBAL 加载，路径不存在时静默忽略 OSError。
    """
    import ctypes

    loaded: list[str] = []
    for lib_path in paths:
        try:
            ctypes.CDLL(lib_path, mode=ctypes.RTLD_GLOBAL)
            loaded.append(lib_path)
        except OSError:
            pass
    return loaded


def _ensure_npu_acl_context(protocol: str, ascend_device: int) -> bool:
    """为 Ascend NPU 版 Mooncake 绑定初始化 ACL context。

    A5/A2 真机实证：NPU 版 Mooncake 无论 protocol 为 ascend 还是 tcp，
    都会无条件安装 AscendDirectTransport；未调用 torch.npu.set_device 时
    store.setup() 会报 rc=-600 (ctx is NULL)。
    - protocol == "ascend"：要求 torch + torch_npu 并调用 set_device。
    - protocol != "ascend"：best-effort；仅在 torch + torch_npu 已安装且
      torch.npu.is_available() 为真时调用 set_device，非 NPU 主机静默忽略。
    """
    if protocol == "ascend":
        import torch
        import torch_npu  # noqa: F401

        torch.npu.set_device(ascend_device)
        return True

    try:
        import torch
        import torch_npu  # noqa: F401
    except ImportError:
        return False

    npu = getattr(torch, "npu", None)
    if npu is None:
        return False
    is_available = getattr(npu, "is_available", None)
    if not callable(is_available) or not is_available():
        return False
    npu.set_device(ascend_device)
    return True


def load_ascend_local_comm_res(
    ascend_device: int | str,
    *,
    comm_res_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> str | None:
    """按设备号 best-effort 加载 HIXL UB 端点 JSON 到 ``ASCEND_LOCAL_COMM_RES``。

    路径约定（对齐 DeepInfer A5 ``prefix_cache_worker_hook.py``）：
    ``<ASCEND_LOCAL_COMM_RES_PATH 或 /etc/hixlep>/ub_endpoint_npu_<ascend_device>.json``。
    """
    if not overwrite and os.environ.get("ASCEND_LOCAL_COMM_RES"):
        return os.environ["ASCEND_LOCAL_COMM_RES"]

    dev_str = str(ascend_device).strip()
    if not dev_str:
        return None
    base_dir = (
        os.fspath(comm_res_dir)
        if comm_res_dir is not None
        else (
            os.environ.get("ASCEND_LOCAL_COMM_RES_PATH", "").strip()
            or DEFAULT_ASCEND_LOCAL_COMM_RES_DIR
        )
    )
    path = Path(base_dir) / f"ub_endpoint_npu_{dev_str}.json"
    try:
        if not path.is_file():
            return None
        content = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content:
        return None
    os.environ["ASCEND_LOCAL_COMM_RES"] = content
    return content

# mooncake.store 为 lazy import（connect 时）：无 mooncake 安装的环境
# 仍可 import 本模块（离线 key 计算、拓扑解析、单元测试）。


def is_memory_replica(desc: object) -> bool:
    """内存副本谓词。上游绑定是方法，测试对象可以是布尔属性。

    方法对象本身为真。不能把 ``getattr`` 的结果直接当布尔，否则盘副本
    也会去调 ``get_memory_descriptor()``。
    """
    if not hasattr(desc, "is_memory_replica"):
        raise StoreClientError(
            "副本描述没有 is_memory_replica，绑定面不对"
        )
    pred = desc.is_memory_replica
    if callable(pred):
        return bool(pred())
    return bool(pred)


def entry_exists(e) -> bool:
    """batch_is_exist 的成功码：0 = 不存在，1 或 True = 存在。

    其它整数是 ErrorCode（``RPC_FAIL=-900`` 等），不是「存在」。
    调用方应先拒绝这些码；这里也不把任意正数当成存在。
    """
    if e is True or e == 1:
        return True
    if e is False or e == 0:
        return False
    raise StoreClientError(f"batch_is_exist unexpected code {e!r}")


def _is_memory_replica(desc: object) -> bool:
    """内存副本判定。绑定上 is_memory_replica 是方法；测试桩可能是布尔。"""
    flag = getattr(desc, "is_memory_replica", None)
    if flag is None:
        return False
    if callable(flag):
        try:
            return bool(flag())
        except Exception:
            return False
    return bool(flag)


def _buffer_size(buf: object) -> tuple[int | None, tuple[str, ...]]:
    """读副本字节数。成功返回 (size, ())；失败返回 (None, 可见属性名)。"""
    try:
        attrs = tuple(sorted(n for n in dir(buf) if not n.startswith("_")))
    except Exception:
        attrs = ()
    for name in ("size", "size_"):
        if not hasattr(buf, name):
            continue
        val = getattr(buf, name)
        # bool 是 int 的子类，不能当成字节数。
        if callable(val) or isinstance(val, bool) or not isinstance(val, int):
            continue
        if val < 0:
            continue
        return int(val), ()
    return None, attrs


class StoreClientError(RuntimeError):
    """store 绑定调用失败（rc/err 非零、任务终态非成功）。"""


class StoreClient:
    """mooncake store 绑定的生命周期与方法封装。"""

    def __init__(self) -> None:
        self._store = None

    def connect(
        self,
        *,
        local_hostname: str,
        master_server_address: str,
        metadata_server: str = "P2PHANDSHAKE",
        global_segment_size: int = 0,
        local_buffer_size: int = 32 * 1024 * 1024,
        protocol: str = "tcp",
        device_name: str = "",
        ascend_device: int = 0,
    ) -> None:
        """建立 client（注册 UUID + 起心跳）。global_segment_size=0 = 纯控
        制面身份（不挂载 seg、不持有存储）。

        A2/A5 前置仪式（真机冒烟实证）：NPU 版绑定无论 protocol 为 ascend
        还是 tcp 都安装 AscendDirectTransport，而它需要 ACL context（不建则
        setup 报 ctx NULL / rc=-600）。protocol=="ascend" 强制调用
        `torch.npu.set_device(ascend_device)` 并在 `ASCEND_LOCAL_COMM_RES`
        未设时 best-effort 读取 `<ASCEND_LOCAL_COMM_RES_PATH 或 /etc/hixlep>/
        ub_endpoint_npu_<ascend_device>.json`；其他 protocol 在已安装
        torch+torch_npu 且 NPU 可用时同样 best-effort 初始化 ACL context，
        无 NPU 依赖的主机静默跳过。"""
        if self._store is not None:
            raise StoreClientError("already connected")
        if protocol == "ascend":
            load_ascend_local_comm_res(ascend_device, overwrite=False)
        _ensure_npu_acl_context(protocol, ascend_device)
        _preload_openssl_globally()
        from mooncake.store import MooncakeDistributedStore

        store = MooncakeDistributedStore()
        rc = store.setup(
            local_hostname,
            metadata_server,
            global_segment_size,
            local_buffer_size,
            protocol,
            device_name,
            master_server_address,
        )
        if rc != 0:
            # setup 失败的对象仍可能持有已初始化的内部资源（注册线程等），
            # 显式 close 再抛，不靠 GC 碰运气。
            try:
                store.close()
            except Exception:
                pass
            raise StoreClientError(
                f"store setup failed rc={rc} "
                f"host={local_hostname} master={master_server_address}"
            )
        self._store = store

    def close(self) -> None:
        """有序收尾。不 close 则清理由退出期 GC/atexit 承担——旧版本上
        会与在途 RPC/传输线程竞态（间歇 abort/挂起）。"""
        if self._store is not None:
            self._store.close()
            self._store = None

    def _s(self):
        if self._store is None:
            raise StoreClientError("not connected")
        return self._store

    # ------------------------------------------------------------------
    # 存在性
    # ------------------------------------------------------------------

    def is_exist(self, keys: Sequence[str]) -> list[bool]:
        """batch_is_exist → bool 列表（读即续租——保活机制利用这一点）。

        成功只认 0（不存在）、1 或 True（存在）。其它整数是 ErrorCode
        原值（``INTERNAL_ERROR=-1``、``RPC_FAIL=-900``、``RPC_TIMEOUT=-901``），
        抛 StoreClientError，信息里带实际返回值。吞成 False 会让
        「查失败」变成「不在池」：预热终态失败，保活还会把行注销。
        """
        keys = list(keys)
        raw = list(self._s().batch_is_exist(keys))
        failed = [
            (k, e)
            for k, e in zip(keys, raw)
            if e is not True and e is not False and e not in (0, 1)
        ]
        if failed:
            shown = failed[:4]
            tail = "..." if len(failed) > 4 else ""
            raise StoreClientError(
                f"batch_is_exist per-key query failed ({len(failed)}/{len(keys)}): "
                f"{shown}{tail}"
            )
        return [entry_exists(e) for e in raw]

    # ------------------------------------------------------------------
    # 复制任务
    # ------------------------------------------------------------------

    def create_copy_task(self, key: str, targets: Sequence[str]) -> object:
        """发起复制：为 key 在目标 seg 各建一个副本；返回任务 id。

        master 只校验 key 存在 + 目标 seg 已挂载且可分配。重复发起的
        两种归宿（两版本同）：
        - 目标已有 COMPLETE 副本：CopyStart 跳过已占 seg（0.3.11
          `master_service.cpp:1899` / main `:6497`），targets 全占则
          返回空列表 → client 侧 `replica_copy_skipped` 直接成功
          （0.3.11 `client_service.cpp:2604`）——**完成重复 = 幂等成功**；
        - 同 key 有任务在途：CopyStart 报 `OBJECT_HAS_REPLICATION_TASK`
          （0.3.11 `master_service.cpp:1875` / main `:6488`）——
          **在途重复 = 任务失败**，query_task 的 message 带该错误码名
          （`types.cpp:32`）。按 D1 §4 此情形是「别人在干同一件事」，
          不当真失败（MooncakeBackend.query_task 已按此处理）。
        源由 master 选择，源 seg 所在 client 必须在线。
        """
        task_id, err = self._s().create_copy_task(key, list(targets))
        if err != 0:
            raise StoreClientError(
                f"create_copy_task failed err={err} key={key!r} targets={list(targets)}"
            )
        return task_id

    def create_move_task(self, key: str, source: str, target: str) -> object:
        """发起移动：把 key 从源 seg 挪到目标 seg，完成后源副本删除。返回任务 id。

        绑定 `create_move_task(key, source, target) -> (UUID, err)`。一次一个
        key、一个源段、一个目标段——没有 targets 列表，也没有「省略 source
        让 master 挑源」的重载（那是 copy 的行为）。
        """
        task_id, err = self._s().create_move_task(key, source, target)
        if err != 0:
            raise StoreClientError(
                f"create_move_task failed err={err} key={key!r} "
                f"source={source!r} target={target!r}"
            )
        return task_id

    def batch_remove(self, keys: Sequence[str], force: bool = False) -> list[int]:
        """按 key 批量删除，每个 key 的全部副本一起删（全局生效）。

        绑定 `batch_remove(keys, force=False) -> list[int]`：0 成功，负数是
        错误码。长度不符或任一非 0 都当失败抛出，不把「删了一半」报成成功。
        force 默认 false：lease 未过期时 master 拒删。force=True 只跳过
        lease；未完成副本和在途 copy/move（replication task）仍会拒删。
        删除不占新内存，调用方不要为此做容量判断。
        """
        keys = list(keys)
        raw = list(self._s().batch_remove(keys, force))
        if len(raw) != len(keys):
            raise StoreClientError(
                f"batch_remove size mismatch keys={len(keys)} results={len(raw)}"
            )
        failed = [(k, rc) for k, rc in zip(keys, raw) if rc != 0]
        if failed:
            shown = failed[:4]
            tail = "..." if len(failed) > 4 else ""
            raise StoreClientError(
                f"batch_remove failed {len(failed)}/{len(keys)}: {shown}{tail}"
            )
        return raw

    def soft_pin(
        self,
        keys: Sequence[str],
        sizes: Sequence[int],
        addresses: Sequence[int],
        *,
        enable: bool = True,
    ) -> None:
        """空写软钉。复用 setup 已建 client（capsule），不二次 create。

        ``sizes`` / ``addresses`` 来自 admin ``size_`` / ``buffer_address_``。
        方案 1 + replica id：``GetReplicaList`` 旧 id 与 ``UpsertStart`` 返回
        id 相同 → 只 ``UpsertEnd``（End 失败不 Revoke）；id 不同才
        ``UpsertRevoke``；Start 形状不明不 Revoke。地址仅 Start 前 sanity。
        不写数据。
        """
        store = self._s()
        keys = list(keys)
        sizes = [int(s) for s in sizes]
        addresses = [int(a) for a in addresses]
        if (
            len(keys) != len(sizes)
            or len(keys) != len(addresses)
            or not keys
            or any(s <= 0 for s in sizes)
        ):
            raise StoreClientError("软钉读不到唯一的原尺寸/地址，没有钉上")
        capsule_fn = getattr(store, "_get_pyclient_capsule", None)
        if not callable(capsule_fn):
            raise StoreClientError(
                "官方包没有 _get_pyclient_capsule，拿不回已建 client，没有钉上"
            )
        capsule = capsule_fn()
        if capsule is None:
            raise StoreClientError("已建 client 的 capsule 是空的，没有钉上")
        from kvcm.native.empty_pin import empty_soft_pin

        try:
            empty_soft_pin(capsule, keys, sizes, addresses, enable)
        except ImportError as e:
            raise StoreClientError(
                "空写扩展还没加载，没有钉上"
            ) from e
        except RuntimeError as e:
            # native 抛 std::runtime_error；统一成 StoreClientError
            raise StoreClientError(str(e)) from e

    def query_task(self, task_id: object) -> object:
        """查询任务状态（QueryTaskResponse）。"""
        resp, err = self._s().query_task(task_id)
        if err != 0:
            raise StoreClientError(f"query_task failed err={err} task_id={task_id}")
        return resp

    # ------------------------------------------------------------------
    # 副本核验（绑定通道；注意：本通道有续租副作用。
    # 零副作用核验走 HTTP 管理端点。提回仍用这一条累计命中）
    # ------------------------------------------------------------------

    def batch_memory_replica_endpoints(self, keys: Sequence[str]) -> dict[str, list[str]]:
        """key → 内存副本端点映射（batch_get_replica_desc）。"""
        out: dict[str, list[str]] = {k: [] for k in keys}
        descs = self._s().batch_get_replica_desc(list(keys))
        items = descs.items() if isinstance(descs, dict) else zip(keys, descs)
        for key, replicas in items:
            eps: list[str] = []
            for desc in replicas or []:
                if is_memory_replica(desc):
                    mem = desc.get_memory_descriptor()
                    eps.append(mem.buffer_descriptor.transport_endpoint)
            out[str(key)] = eps
        return out
    def batch_memory_replica_sizes(
        self, keys: Sequence[str]
    ) -> dict[str, list[tuple[str, int | None, tuple[str, ...]]]]:
        """一次 batch_get_replica_desc：每个内存副本的 (端点, 字节数, 属性名)。

        字节数在 buffer_descriptor 上。C++ 字段是 AllocatedBuffer::Descriptor::size_
        （allocator.h）；pybind 把它暴露成属性名 size（store_py.cpp
        def_readwrite("size", &size_)，0.3.11 与主线同）。两个名字都读。
        读不到非负整数时字节数为 None，第三项是描述对象上实际看到的属性名
        ——调用方用来报错，不许拿 0 或常数顶上。

        不改 batch_memory_replica_endpoints 的返回类型，也不逐 key get_size。
        """
        out: dict[str, list[tuple[str, int | None, tuple[str, ...]]]] = {
            k: [] for k in keys
        }
        descs = self._s().batch_get_replica_desc(list(keys))
        items = descs.items() if isinstance(descs, dict) else zip(keys, descs)
        for key, replicas in items:
            rows: list[tuple[str, int | None, tuple[str, ...]]] = []
            for desc in replicas or []:
                if not _is_memory_replica(desc):
                    continue
                mem = desc.get_memory_descriptor()
                buf = mem.buffer_descriptor
                endpoint = str(getattr(buf, "transport_endpoint", "") or "")
                size, attrs = _buffer_size(buf)
                rows.append((endpoint, size, attrs))
            out[str(key)] = rows
        return out
