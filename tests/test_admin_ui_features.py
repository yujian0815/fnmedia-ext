"""后台管理页结构回归：长列表折叠与272管理功能，不涉及播放策略。"""
from __future__ import annotations

import re
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import admin_ui


class AdminUiFeatureTests(unittest.TestCase):
    def test_unique_ids_and_layout_preserved(self):
        html = admin_ui.ADMIN_HTML
        ids = re.findall(r'id="([A-Za-z0-9_]+)"', html)
        self.assertEqual({k: v for k, v in Counter(ids).items() if v > 1}, {})
        expected = {"overview", "library", "sources", "importsub", "pan",
                    "playback", "search", "network", "data", "about"}
        sections = set(re.findall(r'<section class="page[^>]*id="page-([^"]+)"', html))
        self.assertEqual(sections, expected)
        self.assertEqual(len(sections), 10)
        nav_pages = set(re.findall(r'data-page="([^"]+)"', html))
        self.assertEqual(nav_pages, expected)
        self.assertNotIn("page-quality", html)
        self.assertNotIn("page-xiaoya", html)
        # 移动端核心导航 + 更多面板覆盖全部页面，无不可达功能。
        self.assertIn('id="moreNav"', html)
        self.assertIn('id="moreNavBtn"', html)
        self.assertIn('function toggleMoreNav()', html)

    def test_cards_live_in_their_functional_sections(self):
        html = admin_ui.ADMIN_HTML

        def section(page):
            start = html.index(f'id="page-{page}"')
            end = html.find('<section class="page', start + 1)
            return html[start:end if end >= 0 else len(html)]

        for element, page in (("prioRows", "sources"), ("healthRows", "sources"),
                              ("drpyMgmt", "importsub"), ("nodePill", "importsub"),
                              ("panCard-quark", "pan"), ("jvmPill", "pan"),
                              ("lineFastest", "playback"), ("adfEnable", "playback"),
                              ("onlineFirst", "search"), ("subProxyUrl", "network"),
                              ("srcProxyUrl", "network"), ("updProxy", "network"),
                              ("onlineBox", "data"), ("cacheGrid", "data"),
                              ("updCur", "about"), ("panLibEnabled", "library")):
            with self.subTest(element=element, page=page):
                self.assertIn(f'id="{element}"', section(page))

    def test_long_resource_list_collapse_and_filter(self):
        html = admin_ui.ADMIN_HTML
        for token in ('id="srcCollapseBar"', 'id="srcCollapseTxt"', 'id="srcFilter"',
                      'const PREVIEW=12', 'view=srcs.slice(0,PREVIEW)',
                      'function toggleSrcCollapse()', 'function toggleBox(',
                      'id="onlineBox"'):
            self.assertIn(token, html)
        self.assertIn('collapsed&&!q&&srcs.length>PREVIEW', html)
        self.assertIn('tr[data-id]', html)

    def test_cms_proxy_cache_t4_management_present(self):
        html = admin_ui.ADMIN_HTML
        for token in ('data-edit', 'function openSrcEdit(', 'function saveSrcEdit(',
                      'function exportCmsSources(', 'function importCmsFile(',
                      'id="srcEditMask"', 'id="srcProxyUrl"', 'function initSrcProxy(',
                      'id="cacheGrid"', 'function loadCacheStatus(', 'function clearCaches(',
                      'id="t4Enabled"', 'function saveT4Cfg(',
                      'function sourceProbeStart(', 'function sourceProbeCancel('):
            self.assertIn(token, html)

    def test_android_runtime_ui_removed_and_sidebar_scrolls(self):
        html = admin_ui.ADMIN_HTML
        for token in ('id="page-tvbox"', 'id="ovAndroid"', 'id="naPill"',
                      'sidecarInstall(', 'loadSpiderMgmt(', 'redroid', 'no-android'):
            self.assertNotIn(token, html)
        # 非安卓能力保留：DRPY/Node、网盘和 CMS 管理不被误删。
        self.assertIn('drpyProbe', html)
        self.assertIn('id="page-pan"', html)
        # 侧栏导航在窗口高度不足时自身滚动，不依赖最大化窗口。
        for token in ('flex:1 1 auto;min-height:0', 'overflow-y:auto',
                      'overscroll-behavior:contain', 'scrollbar-width:thin'):
            self.assertIn(token, html)

    def test_subscription_import_and_legacy_sources_are_report_only_without_android(self):
        html = admin_ui.ADMIN_HTML
        for token in ('function renderAndroidSubGroup(', '主线无安卓 · 不导入',
                      '未写入源列表', 'Guard 加固源', '普通 csp_ 爬虫',
                      '安卓源不可用', 'runtime_unavailable', 'target.spider_src',
                      '另有 \'+androidN+\' 个安卓依赖源未导入'):
            self.assertIn(token, html)
        self.assertIn('CMS/T4 新增', html)
        self.assertIn('T4 选片源', html)
        self.assertIn('t4=d.t4||{}', html)
        self.assertNotIn('新增可直接使用', html)
        # 旧安卓管理/导入 JS 不得随新展示层复活。
        for token in ('function importFantaiying(', 'function subToggleGuard(',
                      'enable_guard:"smart"'):
            self.assertNotIn(token, html)

    def test_drpy_local_file_import_entry(self):
        html = admin_ui.ADMIN_HTML
        for token in ('id="drpyImportFile"', 'id="drpyImportName"',
                      'onchange="importDrpyFile(this)"',
                      'async function importDrpyFile(input)',
                      '/v/api/ext/drpy/import-file', '≤2MB', 'rule.title'):
            self.assertIn(token, html)

    def test_takeover_switch_has_real_stop_confirmation_and_recovery_help(self):
        html = admin_ui.ADMIN_HTML
        overview = html[html.index('id="page-overview"'):html.index('id="page-library"')]
        for token in ('id="takeoverCard"', 'id="takeoverEnabled"',
                      'onchange="toggleTakeover(this)"', '飞牛应用中心重新启动插件'):
            self.assertIn(token, overview)
        for token in ('async function toggleTakeover(el)',
                      '/v/api/ext/takeover/disable', '"x-fnmedia-admin":"1"',
                      'body:JSON.stringify({confirm:true})', '确定关闭插件接管吗？',
                      'el.disabled=true'):
            self.assertIn(token, html)

    def test_xiaoya_section_shows_native_wall_state(self):
        html = admin_ui.ADMIN_HTML
        self.assertIn("小雅网盘对接（原生 AList）", html)
        self.assertIn('id="xyWallPill"', html)
        self.assertIn('id="xyWallMsg"', html)
        self.assertIn("function xyWallState(", html)
        self.assertIn("免登录镜像密码可留空", html)

    def test_donation_card_is_first_in_about_page(self):
        html = admin_ui.ADMIN_HTML
        about = html[html.index('id="page-about"'):html.index('id="moreNav"')]
        self.assertEqual(about.count('id="donateCard"'), 1)
        donate = about.index('id="donateCard"')
        project = about.index('fnmedia-ext · 飞牛影视在线扩展')
        update = about.index('id="updCard"')
        metadata = about.index('id="tmdbCard"')
        disclaimer = about.index('免责声明与版权声明')
        self.assertLess(donate, project)
        self.assertLess(project, update)
        self.assertLess(update, metadata)
        self.assertLess(metadata, disclaimer)

    def test_responsive_design_and_live_playback_chain(self):
        html = admin_ui.ADMIN_HTML
        for token in ('class="card source-list-card"', 'id="liveSummary"',
                      'class="playback-chain"', 'function icon(name)',
                      '@media(max-width:760px)', '.bottom-nav{display:flex',
                      'env(safe-area-inset-bottom',
                      '.source-list-card table tbody tr[data-id]{display:grid',
                      'const navItem=$$("#nav [data-page]")'):
            self.assertIn(token, html)
        # 视觉回归：不使用装饰 emoji、色相渐变或无条件全属性动画。
        for token in ('🎬', '📊', '🧩', 'linear-gradient', 'transition-all'):
            self.assertNotIn(token, html)

    def test_ali_dual_login_entries_present(self):
        """阿里两套登录各一张卡（2026-11-29 架构定稿：两卡，不搞一卡三入口）。

        网页态（转存他人分享 + 原画直链）与开放平台（读取/管理自己盘）是两套
        凭据，界面上必须各能看到登录状态、各自能重扫/重授权。
        """
        html = admin_ui.ADMIN_HTML
        # 两卡各一：网页态、开放平台
        self.assertEqual(html.count('id="panCard-aliWeb"'), 1,
                         "缺「阿里·网页态」卡")
        self.assertEqual(html.count('id="panCard-aliOpen"'), 1,
                         "缺「阿里·开放平台」卡")
        # 旧的一卡三入口形态必须消失
        self.assertNotIn('id="panCard-ali"', html, "旧的一卡三入口还在")
        # 4 张卡 + 1 处模板串 = 5
        self.assertEqual(len(re.findall(r'panCard-', html)), 5,
                         "卡片数量不对：应为 4 张卡 + 1 处模板串")
        # 显式路由表：两卡都映射到服务端 ali/ 前缀
        for pat in (r'aliWeb\s*:\s*"ali/"', r'aliOpen\s*:\s*"ali/"'):
            self.assertRegex(html, pat, "PAN_ROUTE 未把两卡都映射到 ali/")
        # 两套入口的取码/轮询/凭据接线都要在
        for token in ('webqr/start', 'webqr/poll', 'webtoken',
                      'qr/start', 'qr/poll', 'cred'):
            self.assertTrue(token in html, "两套登录缺入口：%s" % token)
        # 回归：内嵌网页与旧写死高度不得回来
        self.assertNotIn('<iframe', html)
        self.assertNotIn('height:780px', html)

    def test_272_button_system_covers_real_button_elements(self):
        html = admin_ui.ADMIN_HTML
        self.assertIn('.btn,main button,.main button', html)
        for kind in ('primary', 'success', 'danger', 'warn', 'ghost'):
            self.assertIn(f'button.{kind}', html)
        self.assertIn('main button:focus-visible', html)


    def test_pan_qr_deadline_allows_open_platform_confirm(self):
        html = admin_ui.ADMIN_HTML
        self.assertIn("PAN_DEADLINE=Date.now()+120000", html)
        self.assertIn("二维码已超过 120 秒未确认", html)

    def test_admin_login_bridge_for_ext_write_403(self):
        html = admin_ui.ADMIN_HTML
        self.assertIn('id="adminLoginBanner"', html)
        self.assertIn('function openMediaLogin()', html)
        self.assertIn('window.open("/v/","fnmedia_login")', html)
        self.assertIn('function adminNeedLogin(', html)
        self.assertIn('/v/api/ext/whoami', html)
        # jpost 收到 403 管理员拒绝时走登录桥而非直接失败
        self.assertIn('j.code===403', html)
        self.assertIn('adminNeedLogin(', html)


if __name__ == "__main__":
    unittest.main()
