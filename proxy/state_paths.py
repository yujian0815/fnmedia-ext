"""运行期持久化数据目录（跨版本升级保留）。

应用中心升级会重建 repo 目录：只有 repo/state 会在升级前被打包、升级后还原
（见 packaging/fpk/cmd/upgrade_init / upgrade_callback），因此凡是要跨版本保留的
数据（小雅凭证、分类索引、队列、relay、线路墙快照、独立库流等）都必须写入这里，
禁止写进 repo/proxy。

目录优先级：FNM_STATE_DIR（本仓库既有约定）> FNM_DATA_DIR（上游约定）> repo/state。
"""
import os
import shutil

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _root() -> str:
    return (os.environ.get("FNM_STATE_DIR")
            or os.environ.get("FNM_DATA_DIR")
            or os.path.join(_REPO_ROOT, "state"))


def data_dir(*parts: str) -> str:
    """repo/state 下的子目录（可用 FNM_STATE_DIR / FNM_DATA_DIR 覆盖根目录），自动创建。"""
    root = _root()
    d = os.path.join(root, *parts) if parts else root
    os.makedirs(d, exist_ok=True)
    return d


def state_path(*parts: str) -> str:
    """状态根目录下的路径（不创建目录）：供模块级常量/单文件状态使用。

    FNM_STATE_DIR/FNM_DATA_DIR 存在时跟随它们，否则仍是 repo/state；生产环境
    不设这两个变量，因此路径与旧版完全一致，只让测试/开发隔离生效。
    """
    return os.path.join(_root(), *parts)


def migrate_file(name: str, mode: int = 0o600, prefer_newer: bool = False) -> str:
    """旧版本写在 repo/proxy/<name> 的单个文件，搬到 state/<name>。

    默认目标已存在时以目标为准（不覆盖新数据）；prefer_newer=True 时若旧文件
    修改时间晚于目标，则用旧文件覆盖（用于把升级后用户重新填写的凭证带回 state）。
    旧文件删除失败也无害。
    """
    dst = os.path.join(data_dir(), name)
    src = os.path.join(_REPO_ROOT, "proxy", name)
    if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(dst):
        need = not os.path.exists(dst)
        if not need and prefer_newer:
            try:
                need = os.path.getmtime(src) > os.path.getmtime(dst) + 1
            except OSError:
                need = False
        if need:
            try:
                shutil.copy2(src, dst)
                os.chmod(dst, mode)
                os.remove(src)
            except OSError:
                pass
    return dst


def migrate_tree(*rel_parts: str) -> str:
    """旧版本写在 repo/proxy/state/<rel> 的目录，合并搬到 state/<rel>。"""
    dst = data_dir(*rel_parts)
    src = os.path.join(_REPO_ROOT, "proxy", "state", *rel_parts)
    if os.path.isdir(src) and os.path.abspath(src) != os.path.abspath(dst):
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            shutil.rmtree(src, ignore_errors=True)
        except OSError:
            pass
    return dst
