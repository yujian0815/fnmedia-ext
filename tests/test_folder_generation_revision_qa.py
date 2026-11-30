"""folder generation revision 契约 QA（属主：测试工程师；候选期唯一写者）。

覆盖 2a 第三件修法的可断言面：
  A. AST 结构：revision 取号必须"每 guid 一批一次"（记忆化不得被写坏）。
  B. store 层隔离：A 卡提交不得顶高 B 卡的 revision（"没顶号"不能只是巧合）。

只读旁证 + 内存 store；不连网、不起服务、不改产品。
"""
import ast
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
if str(ROOT / "proxy") not in sys.path:
    sys.path.insert(0, str(ROOT / "proxy"))

FN = "_next_folder_revision"
CACHE = "revs"


def _allocator(call):
    return (isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == FN)


def revision_violations(tree):
    """R1 模块级不得绑定 revs；R2 含取号调用的 For 内只允许 setdefault 形态；
    R3 该 For 所在函数必须有 revs 局部赋值。For 之外的裸调用不判（合法）。"""
    bad = []
    for stmt in tree.body:
        targets = []
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        for t in targets:
            if isinstance(t, ast.Name) and t.id == CACHE:
                bad.append("R1 revs_at_module_scope")
    for node in ast.walk(tree):
        if isinstance(node, ast.Global) and CACHE in node.names:
            bad.append("R1 revs_at_module_scope")
    for fn in (n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        local = any(
            (isinstance(s, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == CACHE for t in s.targets))
            or (isinstance(s, ast.AnnAssign)
                and isinstance(s.target, ast.Name) and s.target.id == CACHE)
            for s in ast.walk(fn))
        for node in ast.walk(fn):
            if not isinstance(node, ast.For):
                continue
            calls = [c for c in ast.walk(node) if _allocator(c)]
            if not calls:
                continue
            allowed = {id(c.args[1]) for c in ast.walk(node)
                       if isinstance(c, ast.Call)
                       and isinstance(c.func, ast.Attribute)
                       and c.func.attr == "setdefault"
                       and isinstance(c.func.value, ast.Name)
                       and c.func.value.id == CACHE
                       and len(c.args) == 2
                       and _allocator(c.args[1])}
            for c in calls:
                if id(c) not in allowed:
                    bad.append(f"R2 bare_call_in_for line~{node.lineno}")
            if not local:
                bad.append(f"R3 revs_local_missing line~{node.lineno}")
    return sorted(set(bad))


GOOD = '''
def persist(merged):
    revs = {}
    for brief in merged:
        rev = revs.setdefault(brief["guid"], _next_folder_revision())
        commit(brief["guid"], rev)


def complete(guid):
    rev = _next_folder_revision()
    commit(guid, rev)
'''

BARE = '''
def persist(merged):
    for brief in merged:
        rev = _next_folder_revision()
        commit(brief["guid"], rev)
'''

MODULE_CACHE = '''
revs = {}


def persist(merged):
    for brief in merged:
        rev = revs.setdefault(brief["guid"], _next_folder_revision())
        commit(brief["guid"], rev)
'''


class RevisionAstScopeTests(unittest.TestCase):
    def test_rules_have_teeth(self):
        """夹具对账：合法形态零违规，两种坏形态各自被抓，规则不得空转。"""
        self.assertEqual(revision_violations(ast.parse(GOOD)), [])
        bare = revision_violations(ast.parse(BARE))
        self.assertTrue(any(v.startswith("R2 ") for v in bare), bare)
        self.assertTrue(any(v.startswith("R3 ") for v in bare), bare)
        cached = revision_violations(ast.parse(MODULE_CACHE))
        self.assertIn("R1 revs_at_module_scope", cached)
        self.assertTrue(any(v.startswith("R3 ") for v in cached), cached)

    def test_proxy_app_allocates_revision_once_per_guid_per_batch(self):
        src = (ROOT / "proxy" / "app.py").read_text(encoding="utf-8")
        bad = revision_violations(ast.parse(src))
        self.assertEqual(bad, [], f"revision 取号结构违规：{bad}")


class RevisionIsolationTests(unittest.TestCase):
    def setUp(self):
        import store as storemod
        self.storemod = storemod
        self.store = storemod.Store()

    def _revision(self, guid):
        state = self.store.get_title_by_guid(guid) or {}
        if "revision" not in state:
            state = (getattr(self.store, "_folder_states", {}) or {}).get(guid) or {}
        return state.get("revision")

    def _merge(self, guid, revision, line):
        return self.store.merge_source_results(
            guid=guid,
            source_hash=f"hash-{guid}",
            phase="complete",
            revision=revision,
            source_results={"s1": {"status": "success_rows",
                                   "lines": {line: [{"index": 0}]}}},
            reason="qa",
        )

    def test_committing_one_card_never_bumps_another(self):
        a, b = "guid-aaaa", "guid-bbbb"
        self._merge(a, 1, "s1::a.m3u8")
        self._merge(b, 1, "s1::b.m3u8")
        before_b = self._revision(b)
        self._merge(a, 2, "s1::a.m3u8")
        after_a = self._revision(a)
        after_b = self._revision(b)
        self.assertEqual(after_a, 2, "A 卡自己的号必须前进")
        self.assertEqual(after_b, before_b, "A 卡提交不得顶高 B 卡的 revision")


if __name__ == "__main__":
    unittest.main(verbosity=2)