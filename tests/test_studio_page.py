"""GitRadar Studio's pages, opened in a real headless browser.

The server tests prove the data; these prove the page draws it. Each test serves the Studio from the same
throwaway install the server tests use, opens a page in headless Chrome, and reads the text it drew. A page
that throws is drawn as "This page could not be shown", so that sentence is the failure these look for.

Chrome is driven over its DevTools pipe (--remote-debugging-pipe: JSON messages ending in a NUL byte, on
file descriptors 3 and 4), so nothing beyond the standard library is needed. The page keeps a connection
open, so Chrome's own --dump-dom never returns; reading the drawn text through the pipe does.

A browser is needed: CHROME names one, otherwise the usual names are looked for on the PATH. With none,
the tests are skipped and say why (GitHub's Ubuntu runners have Chrome, so CI runs them).
"""
import json
import os
import shutil
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_display import seed_display
from test_studio import StudioCase

BROKEN = "This page could not be shown"


def find_chrome():
    named = os.environ.get("CHROME")
    if named:
        return named
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    return None


CHROME = find_chrome()


class Browser:
    """One headless Chrome, driven over the DevTools pipe."""

    def __init__(self, chrome):
        self.profile = tempfile.mkdtemp(prefix="gitradar-chrome-")
        to_chrome_r, self.to_chrome = os.pipe()
        self.from_chrome, from_chrome_w = os.pipe()
        # The child must see the pipe ends as file descriptors 3 (it reads) and 4 (it writes). Copy both out
        # of the way first, since either may already sit on 3 or 4, and keep 3 and 4 open past exec.
        def wire():
            reads, writes = os.dup(to_chrome_r), os.dup(from_chrome_w)
            os.dup2(reads, 3)
            os.dup2(writes, 4)
            os.close(reads)
            os.close(writes)
        self.proc = subprocess.Popen(
            [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
             # A framed page stays in its parent's process, so its frame can be read through the parent.
             "--disable-site-isolation-trials", "--disable-features=IsolateOrigins,site-per-process",
             "--remote-debugging-pipe", f"--user-data-dir={self.profile}", "about:blank"],
            pass_fds=tuple(sorted({3, 4, to_chrome_r, from_chrome_w})), preexec_fn=wire,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self.buffer = b""
        self.next_id = 0

    def send(self, method, params=None, session=None):
        self.next_id += 1
        message = {"id": self.next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        os.write(self.to_chrome, json.dumps(message).encode() + b"\0")
        while True:
            while b"\0" not in self.buffer:
                chunk = os.read(self.from_chrome, 65536)
                if not chunk:
                    raise RuntimeError("Chrome closed the DevTools pipe")
                self.buffer += chunk
            raw, self.buffer = self.buffer.split(b"\0", 1)
            reply = json.loads(raw)
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def open(self, url):
        """A tab on url; returns the session that drives it."""
        target = self.send("Target.createTarget", {"url": url})["targetId"]
        return self.send("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]

    def evaluate(self, session, expression, context=None):
        params = {"expression": expression, "returnByValue": True, "awaitPromise": True}
        if context is not None:
            params["contextId"] = context
        result = self.send("Runtime.evaluate", params, session)
        if "exceptionDetails" in result:
            raise RuntimeError(f"{expression[:60]}: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def frame_context(self, session, wait=20):
        """A script context inside the tab's first child frame, once that frame exists."""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            children = self.send("Page.getFrameTree", {}, session)["frameTree"].get("childFrames") or []
            # Wait for the frame's own page: a world made on its first blank document dies on navigation.
            if children and children[0]["frame"].get("url", "").startswith("http"):
                time.sleep(0.5)
                frame = children[0]["frame"]["id"]
                return self.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "test"},
                                 session)["executionContextId"]
            time.sleep(0.25)
        raise AssertionError("the frame never appeared")

    def drawn(self, session, context=None, wait=20):
        """The text drawn into the main area, once there is some (and the first render has settled)."""
        deadline = time.monotonic() + wait
        text = ""
        while time.monotonic() < deadline:
            text = self.evaluate(session, "(document.querySelector('main') || {}).innerText || ''", context) or ""
            if text.strip():
                time.sleep(0.5)
                return self.evaluate(session, "document.querySelector('main').innerText", context) or text
            time.sleep(0.25)
        return text

    def text_of(self, url, wait=20):
        """The text the page at url has drawn into its main area, once it has drawn some."""
        return self.drawn(self.open(url), wait=wait)

    def close(self):
        try:
            self.send("Browser.close")
        except (OSError, RuntimeError):
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        os.close(self.to_chrome)
        os.close(self.from_chrome)
        shutil.rmtree(self.profile, True)


@unittest.skipUnless(CHROME, "no Chrome or Chromium found; set CHROME to run the page tests")
class PageTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.server = self.module.make_server(self.studio, 0, token="tok")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.browser = Browser(CHROME)
        self.addCleanup(self.browser.close)

    def page(self, route):
        text = self.browser.text_of(f"http://127.0.0.1:{self.port}/#/{route}")
        self.assertTrue(text.strip(), f"#/{route}: the Studio drew nothing")
        return text

    def open_landscape(self, route="map"):
        tab = self.browser.open("about:blank")
        self.browser.send("Page.enable", {}, tab)
        self.browser.send("Page.addScriptToEvaluateOnNewDocument", {"source": """
            window.mapErrors = [];
            addEventListener('error', e => mapErrors.push(e.message));
            addEventListener('unhandledrejection', e => mapErrors.push(String(e.reason)));
        """}, tab)
        self.browser.send("Page.navigate", {"url": f"http://127.0.0.1:{self.port}/#/{route}"}, tab)
        self.assertNotIn(BROKEN, self.browser.drawn(tab))
        if route.startswith("map"):
            self.wait_js(tab, "document.querySelector('#land-canvas') && LANDSCAPE.scale")
        return tab

    def assert_landscape_clean(self, tab):
        self.assertNotIn(BROKEN, self.browser.evaluate(tab, "document.querySelector('main').innerText"))
        self.assertEqual(self.browser.evaluate(tab, "window.mapErrors"), [])

    def test_landscape_empty(self):
        self.assertIn("python3 scripts/gitradar-map.py build --settings config/settings.json", self.page("map"))

    def test_landscape_canvas_regions_and_undo(self):
        self.seed_landscape()
        tab = self.open_landscape()
        js = self.browser.evaluate
        self.assertTrue(js(tab, """(() => {
            const c = $('#land-canvas');
            return c.getContext('2d').getImageData(0,0,c.width,c.height).data.some(v => v);
        })()"""))
        js(tab, """$('[data-field=scope][data-id=useful]').click();
            $('[data-field=color][data-id=verdict]').click(); $('.land-isolate').click()""")
        self.assertEqual(js(tab, "[LANDSCAPE.scope, LANDSCAPE.color, LANDSCAPE.isolated]"), ["useful", "verdict", 0])
        js(tab, "$('.land-isolate').click(); $('[data-act=land-rename]').click()")
        js(tab, "$('#land-name input').value='<script>bad()</script>'; $('#land-name').requestSubmit()")
        self.wait_js(tab, "document.body.innerText.includes('plain region name')")
        self.assertFalse(self.studio.state().get("map_region_names"))
        submit = "$('#land-name input').value='Weather data'; $('#land-name').requestSubmit()"
        js(tab, submit)
        self.wait_js(tab, "$('.land-region').innerText.includes('Weather data')")
        js(tab, "undoLast()")
        self.wait_js(tab, "!$('.land-region').innerText.includes('Weather data')")
        js(tab, "$('[data-act=land-rename]').click();" + submit)
        self.wait_js(tab, "$('.land-region').innerText.includes('Weather data')")
        self.assert_landscape_clean(tab)
        self.seed_landscape(offset=4)
        rebuilt = self.open_landscape()
        self.assertIn("Weather data", js(rebuilt, "$('.land-region').innerText"))
        js(rebuilt, "$('[data-act=land-rename]').click(); $('[data-act=land-reset-name]').click()")
        self.wait_js(rebuilt, "!$('.land-region').innerText.includes('Weather data')")
        js(rebuilt, "undoLast()")
        self.wait_js(rebuilt, "$('.land-region').innerText.includes('Weather data')")
        self.assert_landscape_clean(rebuilt)

    def test_landscape_large_canvas_batches_and_coalesces(self):
        self.seed_landscape()
        tab = self.open_landscape()
        result = self.browser.evaluate(tab, """(async () => {
            const points = Array.from({length: 12300}, (_, i) => ({
                n:'org/r'+i, x:(i%123)/123, y:Math.floor(i/123)/100, g:[i%32], nb:[]
            }));
            indexLandscape({points, levels:[{count:32, groups:[]}], twins:[]});
            render();
            const canvas = $('#land-canvas'), ctx = canvas.getContext('2d');
            await new Promise(requestAnimationFrame);
            const coords = LANDSCAPE.coords;
            let fills = 0, draws = 0;
            const fill = ctx.fill.bind(ctx), clear = ctx.clearRect.bind(ctx);
            ctx.fill = () => { fills++; fill(); };
            ctx.clearRect = (...args) => { draws++; clear(...args); };
            for (let i=0; i<20; i++) canvas.dispatchEvent(new WheelEvent('wheel', {deltaY:-2}));
            await new Promise(requestAnimationFrame);
            return [coords instanceof Float32Array, coords === LANDSCAPE.coords, coords.length,
                    draws, fills, LANDSCAPE.zoom > 1];
        })()""")
        self.assertEqual(result, [True, True, 24600, 1, 12, True])
        self.assert_landscape_clean(tab)

    def test_landscape_detail_neighbors_and_compare(self):
        self.seed_landscape()
        for route in ("today?view=all", "library/page/owner-repo1"):
            tab = self.open_landscape(route)
            js = self.browser.evaluate
            self.assertEqual(js(tab, "$$('.closest-meaning [data-act=land-compare]').length"), 3)
            js(tab, "$('.closest-meaning [data-act=land-compare]').click()")
            self.wait_js(tab, "$('[data-submit=cmp-save]')")
            js(tab, "closeModal(); $('.closest-meaning a.btn').click()")
            self.wait_js(tab, "LANDSCAPE.selectedRepo === 'owner/repo2' && $('.land-inspector')")
            self.assert_landscape_clean(tab)

    def test_landscape_rebuild_before_rename_refreshes_points(self):
        self.seed_landscape()
        tab = self.open_landscape()
        js = self.browser.evaluate
        js(tab, "$('[data-act=land-rename]').click()")
        self.seed_landscape(offset=4)
        js(tab, "$('#land-name input').value='My sensors'; $('#land-name').requestSubmit()")
        self.wait_js(tab, "$('.land-region').innerText.includes('My sensors')")
        self.assertEqual(js(tab, "LANDSCAPE.points[0].g"), [4])
        self.assertEqual(js(tab, "landscapeLabel(landscapeGroup(landscapePoint('owner/repo1')))"), "My sensors")
        self.assertEqual(js(tab, "LANDSCAPE.meta.generated_at"), "2026-12-10T00:00:04")
        self.assert_landscape_clean(tab)

    def test_landscape_malformed_dreams_still_render(self):
        path = self.seed_landscape() / "map-dreams.json"
        for proposals in ([{}], 5):
            with self.subTest(proposals=proposals):
                path.write_text(json.dumps(dict(proposals=proposals)))
                tab = self.open_landscape("map?shelf=dreams")
                self.assertTrue(self.browser.evaluate(tab, "!!$('[data-act=land-dream]') && !$('.land-dream')"))
                self.assert_landscape_clean(tab)

    def test_landscape_offscreen_targets_center_on_jump_link_and_return(self):
        self.seed_landscape()
        tab = self.open_landscape()
        js = self.browser.evaluate
        js(tab, """for (let i = 0; i < 6; i++) $('[data-zoom=in]').click()""")
        zoom = js(tab, "LANDSCAPE.zoom")
        self.assertGreaterEqual(zoom, 6)
        self.wait_js(tab, "LANDSCAPE.scale > 5 * Math.min($('#land-canvas').clientWidth, $('#land-canvas').clientHeight)")

        def pan_away(index):
            js(tab, """for (let i = 0; i < 32; i++)
                $('#land-canvas').dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight'}))""")
            self.wait_js(tab, f"LANDSCAPE.coords[{2 * index}] < 0")

        def assert_centered(index):
            self.wait_js(tab, f"LANDSCAPE.selectedRepo === LANDSCAPE.points[{index}].canonical"
                              f" && Number.isFinite(LANDSCAPE.coords[{2 * index}])")
            x, y, width, height, scope, current_zoom = js(tab, f"""[
                LANDSCAPE.coords[{2 * index}], LANDSCAPE.coords[{2 * index + 1}],
                $('#land-canvas').clientWidth, $('#land-canvas').clientHeight, LANDSCAPE.scope, LANDSCAPE.zoom]""")
            self.assertAlmostEqual(x, width / 2, delta=1)
            self.assertAlmostEqual(y, height / 2, delta=1)
            self.assertEqual((scope, current_zoom), ("all", zoom))

        pan_away(0)
        js(tab, """$('[data-submit=land-search] input').value='owner/repo1';
                   $('[data-submit=land-search]').requestSubmit()""")
        assert_centered(0)
        for _ in range(2):
            pan_away(2)
            js(tab, """$('.land-card a[href="#/map?sel=old%2Fone"]').click()""")
            assert_centered(2)
        pan_away(2)
        js(tab, "go('#/home')")
        self.wait_js(tab, "ROUTE.place === 'home' && !LANDSCAPE.selectedRepo")
        js(tab, "history.back()")
        assert_centered(2)
        self.assert_landscape_clean(tab)

    def test_landscape_dot_preserves_filtered_view_and_hidden_jump_resets(self):
        self.seed_landscape()
        self.studio.dream({"deterministic": True})
        tab = self.open_landscape("map?shelf=dreams")
        js = self.browser.evaluate
        js(tab, """$('[data-act=land-highlight]').click();
            $('[data-field=scope][data-id=unmarked]').click();
            Object.assign(LANDSCAPE, {isolated:1, x:.59, y:.61, zoom:1.4}); render()""")
        self.wait_js(tab, "Number.isFinite(LANDSCAPE.coords[6])")
        x, y = js(tab, """(() => {
          const rect = $('#land-canvas').getBoundingClientRect();
          return [rect.left+LANDSCAPE.coords[6],rect.top+LANDSCAPE.coords[7]];
        })()""")
        for event in ("mousePressed", "mouseReleased"):
            self.browser.send("Input.dispatchMouseEvent", dict(type=event, button="left", x=x, y=y, clickCount=1), tab)
        self.wait_js(tab, "LANDSCAPE.selectedRepo === 'new/find'")
        self.assertEqual(js(tab, """[LANDSCAPE.scope, LANDSCAPE.isolated, LANDSCAPE.x, LANDSCAPE.y,
                         LANDSCAPE.zoom, !!LANDSCAPE.highlight]"""), ["unmarked", 1, .59, .61, 1.4, True])
        js(tab, """$('[data-submit=land-search] input').value='owner/repo1';
                   $('[data-submit=land-search]').requestSubmit()""")
        self.wait_js(tab, "LANDSCAPE.selectedRepo === 'owner/repo1'")
        self.assertEqual(js(tab, "[LANDSCAPE.scope, LANDSCAPE.isolated, LANDSCAPE.x, LANDSCAPE.highlight]"),
                         ["all", None, .12, None])
        self.assert_landscape_clean(tab)

    def test_landscape_controls_keep_keyboard_focus(self):
        self.seed_landscape()
        tab = self.open_landscape("map?shelf=twins")
        js = self.browser.evaluate
        for control in ("land-level", "land-links", "land-threshold", "land-quarantine", "land-hide"):
            with self.subTest(control=control):
                focused = js(tab, f"""(() => {{
                    const input = $('[data-change="{control}"]');
                    input.focus();
                    input.dispatchEvent(new Event('change', {{bubbles:true}}));
                    return document.activeElement.id;
                }})()""")
                self.assertEqual(focused, control)
        js(tab, "$('#land-links').focus()")
        for _ in range(2):
            for event in ("keyDown", "keyUp"):
                self.browser.send("Input.dispatchKeyEvent", dict(type=event, key="ArrowRight",
                                                                 code="ArrowRight", windowsVirtualKeyCode=39), tab)
        self.assertEqual(js(tab, "LANDSCAPE.links"), 2)
        self.assert_landscape_clean(tab)

    def test_landscape_configured_twin_threshold(self):
        self.seed_landscape()
        self.studio.settings["map.twin_threshold"] = .975
        tab = self.open_landscape("map?shelf=twins")
        js = self.browser.evaluate
        self.assertEqual(js(tab, "LANDSCAPE.threshold"), .975)
        self.assertEqual(js(tab, "$$('#land-threshold option').map(o=>Number(o.value))"), [.9, .93, .95, .975])
        self.assertFalse(js(tab, "!!$('.land-card')"))
        self.assert_landscape_clean(tab)

    def test_landscape_deferred_neighbors_never_fetch_full_map_in_details(self):
        from unittest.mock import patch

        self.seed_landscape()
        summary = self.studio.data()["mapSummary"]
        summary.update(neighbors={}, neighborsDeferred=True)
        with patch.object(self.studio, "map_summary", return_value=summary):
            tab = self.open_landscape("library/page/owner-repo1")
            js = self.browser.evaluate
            self.wait_js(tab, "$$('.closest-meaning [data-act=land-compare]').length === 3")
            js(tab, "$$('.closest-meaning [data-act=land-compare]')[2].click()")
            self.wait_js(tab, "$('[data-submit=cmp-save]')")
            js(tab, "closeModal(); $('[data-act=compare-with]').click()")
            self.wait_js(tab, "$('input[name=cw]')")
            self.assertIn("new/find", js(tab, "$$('.picker-list input').slice(0,3).map(i=>i.value)"))
            js(tab, "closeModal(); go('#/today?view=all')")
            self.wait_js(tab, "ROUTE.place === 'today' && $('.closest-meaning')")
            urls = js(tab, "performance.getEntriesByType('resource').map(e=>new URL(e.name).pathname)")
            self.assertNotIn("/api/map", urls)
            self.assertEqual(urls.count("/api/map/neighbors"), 1)
            self.assert_landscape_clean(tab)

    def test_landscape_promote_conflict_preserves_evidence(self):
        self.seed_landscape()
        proposal = self.studio.dream({"deterministic": True})["dreams"]["proposals"][0]
        self.studio.create_idea(proposal["title"], "Existing", "Earlier")
        tab = self.open_landscape("map?shelf=dreams")
        js = self.browser.evaluate
        js(tab, "$('[data-act=land-promote]').click()")
        self.wait_js(tab, "$('#ni-title')")
        self.assertEqual(js(tab, "[$('#ni-title').value, $('#ni-pitch').value, $('#ni-problem').value]"),
                         [proposal[k] for k in ("title", "pitch", "gap")])
        js(tab, "$('#ni-title').value='Alternate weather project'; $('[data-act=idea-create]').click()")
        self.wait_js(tab, "ROUTE.place === 'ideas' && ROUTE.parts[1] === 'evidence'")
        self.assertEqual(js(tab, "ideaState(ROUTE.parts[0]).added.map(b=>b.name).sort()"), ["owner/repo1", "owner/repo2"])
        js(tab, "saveNow()")
        again = self.open_landscape("map?shelf=dreams")
        self.assertIn("In Ideas", js(again, "$('.land-dream').innerText"))
        self.assertTrue(js(again, """!!$('.land-dream a[href="#/ideas/alternate-weather-project/evidence"]')"""))
        self.assert_landscape_clean(again)

    def test_landscape_dream_feedback_when_repeated(self):
        self.seed_landscape()
        tab = self.open_landscape("map?shelf=dreams")
        for text in ("Updated proposals", "already shown"):
            self.browser.evaluate(tab, "$('[data-act=land-dream]').click()")
            self.wait_js(tab, f"$('#toasts').innerText.includes('{text}')")
        self.assert_landscape_clean(tab)

    def test_landscape_shelves_and_saved_supersedes(self):
        self.seed_landscape()
        tab = self.open_landscape("map?shelf=beside")
        js = self.browser.evaluate
        js(tab, """$('.land-card [data-m=want][data-name="old/one"]').click()""")
        self.wait_js(tab, "!$('.land-cards').innerText.includes('old/one')")
        js(tab, """$('a[href="#/map?shelf=twins"]').click()""")
        self.wait_js(tab, "ROUTE.q.get('shelf') === 'twins' && $('.land-card')")
        self.assertNotIn("Merge pages", js(tab, "$('.land-card').innerText"))
        self.assertEqual(js(tab, "$$('.land-card [data-act=land-library]').length"), 2)
        js(tab, "$('.land-card [data-act=land-compare]').click()")
        self.wait_js(tab, "$('[data-submit=cmp-save]')")
        js(tab, """$('#cmp-relation').value='supersedes';
            $('#cmp-relation').dispatchEvent(new Event('change', {bubbles:true}));
            $('#cmp-rationale').value='Handles batched observations';
            $('[data-submit=cmp-save] button').click()""")
        self.wait_js(tab, "$('#cmp-saved').innerText.includes('Handles batched observations')")
        self.assertFalse(js(tab, "!!$('.land-card')"))
        again = self.open_landscape("map?shelf=twins")
        self.assertEqual(js(again, "[D.comparisons[0].relation, D.comparisons[0].rationale]"),
                         ["supersedes", "Handles batched observations"])
        self.assertFalse(js(again, "!!$('.land-card')"))
        js(again, "$('[data-change=land-hide]').click()")
        self.assertIn("owner/repo2", js(again, "$('.land-card').innerText"))
        self.assert_landscape_clean(again)
        self.assert_landscape_clean(tab)

    def test_landscape_dream_highlight_dismiss_promote_and_undo(self):
        folder = self.seed_landscape()
        doc = self.studio.dream({"deterministic": True})["dreams"]
        doc["proposals"][0]["title"] = "<script>bad()</script>"
        self.module.dreaming.write_dreams(folder, doc)
        tab = self.open_landscape("map?shelf=dreams")
        js = self.browser.evaluate
        self.assertEqual(js(tab, "$('.land-dream h2').textContent"), "<script>bad()</script>")
        self.assertFalse(js(tab, "!!$('.land-dream script')"))
        js(tab, "$('[data-act=land-highlight]').click()")
        self.assertEqual(js(tab, "LANDSCAPE.highlight.groups.size"), 2)
        js(tab, "$('[data-act=land-clear]').click(); $('[data-act=land-dismiss]').click()")
        self.wait_js(tab, "!$('.land-dream')")
        js(tab, "undoLast()")
        self.wait_js(tab, "$('.land-dream')")
        js(tab, "$('[data-act=land-dream]').click()")
        self.wait_js(tab, "$('.land-dream h2')?.innerText.includes('Sensors')")
        proposal = js(tab, "visibleDreams()[0]")
        js(tab, "$('[data-act=land-promote]').click()")
        self.wait_js(tab, "ROUTE.place === 'ideas' && ROUTE.parts[1] === 'evidence'")
        rec = js(tab, "idea(ROUTE.parts[0])")
        brief = (Path(self.ideas) / rec["file"]).read_text()
        self.assertIn(proposal["pitch"], brief)
        self.assertIn(proposal["gap"], brief)
        js(tab, "saveNow()")
        added = js(tab, "ideaState(ROUTE.parts[0]).added")
        self.assertEqual({e["name"] for e in added}, {"owner/repo1", "owner/repo2"})
        self.assertTrue(all(e["rel"] == "build" and e["source"] == "Cross-region dreaming" for e in added))
        self.assertEqual(self.studio.state()["studio"]["ideas"][rec["id"]]["added"], added)
        self.assertIn("owner/repo2", js(tab, "$('main').innerText"))
        js(tab, "undoLast()")
        self.wait_js(tab, "ROUTE.place === 'map' && $('.land-dream')")
        self.assertFalse((Path(self.ideas) / rec["file"]).exists())
        self.assertNotIn(rec["id"], js(tab, "S.ideas"))
        self.assert_landscape_clean(tab)

    def test_landscape_agent_public_context(self):
        from unittest.mock import patch

        self.seed_landscape()
        seed_display(Path(self.data))
        self.radar.set_outcome_note("owner/repo1", "Private memo")
        self.radar.set_outcome_deferral("owner/repo1", dict(until="2000-01-01", reason="Private reminder"))
        agent = self.server.RequestHandlerClass.agent
        with (patch.object(self.module.Agent, "status", return_value={"ready": True}),
              patch.object(agent, "ask", return_value={"html": "<p>Received</p>"}) as ask):
            tab = self.open_landscape("map?sel=owner/repo1")
            self.browser.evaluate(tab, "$('[data-act=agent]').click(); $('[data-act=agent-ask]').click()")
            self.wait_js(tab, "$('#agent-log').innerText.includes('Received')")
            context = ask.call_args.args[2]
        self.assertEqual(context["repo"]["region"], "Sensors")
        self.assertEqual(len(context["repo"]["similar"]), 3)
        self.assertTrue(all(set(row) == {"name", "sim"} for row in context["repo"]["similar"]))
        for private in ("Private memo", "Private reminder", "git_remote", self.root, "local_installs", "verdict_meta"):
            self.assertNotIn(private, json.dumps(context))
        self.assert_landscape_clean(tab)

    def test_subjects_are_text_and_marks_are_scoped(self):
        from contextlib import closing
        import gitradar_signals_core as core

        key = "owner/repo1"
        with closing(core.open_writer(self.radar.SIGNALS_DB_FILE)) as db, db:
            core.upsert_family(db, key, "rubric", {"rubric_total": 9})
            core.replace_repo_subjects(db, key, "head", [
                dict(subdir=x, kind="skill", manifest_path=x + "/SKILL.md", name="<script>",
                     description="<img src=x onerror=alert(1)>") for x in ("skills/a", "<script>")], "now")
        tab, text = self.open_queue()
        self.assertIn("Rubric 9/12 (AI)", text)
        self.assertIn("Skills & plugins (2)", text)
        self.assertFalse(self.browser.evaluate(tab, "!!document.querySelector('.subject-list :is(img, script)')"))
        self.browser.evaluate(tab, """document.querySelector('.subject-list [data-m="useful"][data-name="owner/repo1::skills/a"]').click()""")
        self.wait_js(tab, "!marking")
        self.assertEqual(self.record(key + "::skills/a")[0], "useful")
        self.assertIsNone(self.record(key)[0])
        self.assertIn("Skills & plugins (2)", self.page("library/page/owner-repo1"))

    def test_due_subject_uses_its_own_verdict_and_undo_restores_parent_metadata(self):
        parent = "owner/repo1"
        child = parent + "::skills/a"
        stamp = "2026-01-01T00:00:00Z"
        self.radar.set_verdict(parent, "irrelevant", now=stamp,
                               meta=dict(reason_code="security_concern", head_sha="abc1234", pushed_at=stamp))
        original = self.radar.load_outcomes()["verdict_meta"][parent]
        self.radar.set_outcome_deferral(child, {"until": "2000-01-01"})
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=queue")
        self.assertIn(child, self.browser.drawn(tab))
        self.browser.evaluate(tab, """$('[data-act="today-sel"][data-name="owner/repo1::skills/a"]').click()""")
        self.assertEqual(self.selected(tab), child)
        self.press(tab, "1")
        self.wait_js(tab, "!marking")
        self.assertEqual(self.record(child)[0], "useful")
        self.assertEqual(self.record(parent)[0], "irrelevant")

        self.browser.evaluate(tab, "setMark('owner/repo1', 'notforme')")
        self.wait_js(tab, "!marking && !marksOf('owner/repo1').verdict")
        self.assertNotIn(parent, self.radar.load_outcomes()["verdict_meta"])
        self.browser.evaluate(tab, "undoLast()")
        self.wait_js(tab, "!marking && marksOf('owner/repo1').verdict === 'irrelevant'")
        self.assertEqual(self.radar.load_outcomes()["verdict_meta"][parent], original)

    def test_check_evidence_and_gap_actions(self):
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, """const current = D.ideas[0];
            D.check = {ideaId:current.id, idea:current.title, date:'2026-12-11', found:{exists:0},
              lanes:[], asking:{people:0}, searched:{}, evidence:[],
              decomposition:{sub_capabilities:[{title:'Parse', status:'covered', matches:[{full_name:'sample/parser'}]}],
                uncovered_gaps:[{title:'New step'}, {title:'new step'}, {title:'Ignore',reason:'Index unavailable'}]}};
            location.hash = '#/ideas/' + current.id + '/evidence'""")
        self.wait_js(tab, """document.querySelector('[data-act="add-block"]')""")
        self.browser.evaluate(tab, """$('[data-act="add-block"]').click()""")
        self.wait_js(tab, "ideaEvidence(D.ideas[0]).some(e => e.rel === 'build' && e.name === 'sample/parser')")
        self.browser.evaluate(tab, """const form = $('[data-submit="sanity-check"]');
            form.elements.target.value = 'sample/parser'; form.requestSubmit()""")
        self.wait_js(tab, """$('[data-submit="sanity-check"] [role=status]').textContent.includes('clear')""")
        self.browser.evaluate(tab, "location.hash = '#/ideas/' + D.ideas[0].id + '/plan'")
        self.wait_js(tab, """document.querySelector('[data-act="add-gaps"]')""")
        self.browser.evaluate(tab, """$('[data-act="add-gaps"]').click()""")
        check = "ideaTasks(D.ideas[0]).filter(t => ['new step','ignore'].includes(t.text.toLowerCase())).length"
        self.assertEqual(self.browser.evaluate(tab, check), 1)
        self.browser.evaluate(tab, "undoLast()")
        self.assertEqual(self.browser.evaluate(tab, check), 0)

    def test_quarantine_hidden_on_home_and_queue_until_revealed(self):
        import sqlite3
        from contextlib import closing

        seed_display(Path(self.data))
        with closing(sqlite3.connect(Path(self.data, "repo-signals.sqlite"))) as db:
            db.execute("""UPDATE repo_signals SET lineage_kind='suspected_impersonator',
                          parent_repo='original/tool', caution_flags_json='["suspected_impersonator"]'
                          WHERE repo_norm='owner/repo1'""")
            db.commit()
        self.assertNotIn("owner/repo1", self.page("home"))
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=queue")
        text = self.browser.drawn(tab)
        self.assertNotIn("owner/repo1", text)
        self.assertIn("Show quarantined (1)", text)
        self.browser.evaluate(tab, """document.querySelector('[data-k="quarantined"]').click()""")
        text = self.browser.drawn(tab)
        self.assertIn("owner/repo1", text)
        self.assertIn("Impersonates original/tool", text)
        self.assertIn("Quarantined impersonator", self.page("library/page/owner-repo1"))
        library = self.page("library")
        self.assertIn("Quarantined impersonator", library)
        self.assertNotIn("Show quarantined", library)

    def test_rename_axis_clear_and_undo_write_to_the_original_owner(self):
        from contextlib import closing
        from gitradar_signals_core import open_writer

        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            db.execute("""INSERT INTO repo_signals (repo_norm, lineage_kind, canonical_repo)
                          VALUES ('old/one', 'renamed_or_transferred', 'owner/repo1')""")
            db.commit()
        self.radar.set_outcome_state("old/one", "investigate", True)
        self.radar.set_outcome_state("old/one", "already-known", True)
        self.radar.set_outcome_note("old/one", "Inherited note")
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=all")
        self.assertNotIn(BROKEN, self.browser.drawn(tab))
        self.assertEqual(self.browser.evaluate(tab, "document.querySelector('#repo-note').value"), "Inherited note")
        self.assertEqual(self.selected(tab), "owner/repo1")
        self.press(tab, "4")
        tried = (None, False, True, False)
        self.assertEqual(self.wait_for(lambda: self.record("owner/repo1"), tried), tried)
        effective = self.browser.evaluate(tab, "marksOf('owner/repo1')")
        self.assertTrue(effective["want"] and effective["known"] and effective["tried"])
        self.assertEqual(effective["note"], "Inherited note")
        self.assertEqual(self.browser.evaluate(tab, "wantedRows(true).length"), 1)
        self.assertEqual(self.browser.evaluate(tab, "discoveries('queue').length"), 0)
        self.press(tab, "5")
        cleared = (None, True, False, False)
        self.assertEqual(self.wait_for(lambda: self.record("old/one"), cleared), cleared)
        self.assertEqual(self.browser.evaluate(tab, "discoveries('queue').length"), 1)
        self.press(tab, "u")
        restored = (None, True, False, True)
        self.assertEqual(self.wait_for(lambda: self.record("old/one"), restored), restored)
        self.assertEqual(self.record("owner/repo1"), tried)
        self.assertEqual(self.browser.evaluate(tab, "discoveries('queue').length"), 0)

    def test_signal_controls_on_discoveries_and_library(self):
        seed_display(Path(self.data))
        listing = Path(self.runs, "2026-12-10", "github-radar-repos-daily.txt")
        listing.write_text("".join(f"[REPO] owner/repo{i} | score:90\n" for i in range(1, 5)))
        for i in range(2, 5):
            Path(self.library, f"owner-repo{i}.md").write_text(f"---\ntitle: owner/repo{i}\n---\n")
        for route, selector in (("today?view=all&day=2026-12-10", ".list-body .t"), ("library", "tbody .t")):
            tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/{route}")
            text = self.browser.drawn(tab)
            self.assertNotIn(BROKEN, text)
            for label in ("Vitality unknown (stale)", "Star farm penalty", "Relevance 70", "Readiness 80",
                          "possible_overlap", "No cautions", "Cautions unknown", "Weekly new"):
                self.assertIn(label, text)

            def choose(label, value):
                self.browser.evaluate(tab, f"""(() => {{
                    const el = document.querySelector('select[aria-label="{label}"]');
                    el.value = '{value}';
                    el.dispatchEvent(new Event('change', {{bubbles:true}}));
                }})()""")

            def names():
                return self.browser.evaluate(tab, f"""[...document.querySelectorAll('{selector}')]
                    .map(e => e.textContent).filter(name => name.startsWith('owner/repo'))""")

            for label, value, expected in [
                ("Vitality", "active", [1]), ("Vitality", "unknown", [3, 4]),
                ("Platform fit", "linux-or-wsl", [2]), ("Buy-in", "paid-api", [1]),
                ("Cautions", "none", [1]), ("Cautions", "any", [2]), ("Cautions", "sparse-tree", [2]),
                ("Weekly activity", "any", [1, 2, 3]), ("Weekly activity", "substantive_update", [2]),
                ("Weekly activity", "minor_or_code_push", [3]), ("Weekly activity", "new", [1]),
            ]:
                with self.subTest(route=route, label=label, value=value):
                    choose(label, value)
                    self.assertEqual(sorted(names()), [f"owner/repo{i}" for i in expected])
                    choose(label, "")
            choose("Order", "alive")
            self.assertEqual(names(), ["owner/repo2", "owner/repo1", "owner/repo3", "owner/repo4"])
            self.browser.evaluate(tab, """document.querySelector('[data-k="hide"]').click()""")
            self.assertEqual(names(), ["owner/repo2", "owner/repo3", "owner/repo4"])
        self.browser.evaluate(tab, """document.querySelector('[data-act="refresh-installs"]').click()""")
        self.assertEqual(self.wait_for(lambda: len(names()), 4), 4)
        self.assertIn("0 installed", self.browser.drawn(tab))

    def test_missing_and_corrupt_readings_still_draw(self):
        for route in ("today", "library"):
            text = self.page(route)
            self.assertNotIn(BROKEN, text)
            self.assertIn("Vitality unknown", text)
        Path(self.data, "repo-signals.sqlite").write_bytes(b"broken")
        Path(self.data, "local-installs.json").write_bytes(b"broken")
        for route in ("today", "library"):
            self.assertIn("Cautions unknown", self.page(route))

    def test_non_github_page_can_be_read_and_compared_without_marks(self):
        Path(self.library, "outside-tool.md").write_text(
            "---\ntitle: Outside tool\nupstream_url: https://gitlab.com/sample/tool\n---\n"
            "An offline utility for library readers.\n")
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/library/page/outside-tool")
        text = self.browser.drawn(tab)
        self.assertNotIn(BROKEN, text)
        self.assertIn("Outside tool", text)
        self.assertIn("An offline utility for library readers.", text)
        self.assertFalse(self.browser.evaluate(tab, "!!document.querySelector('.markbar, .repo-note')"))
        self.browser.evaluate(tab, """document.querySelector('[data-act="compare-with"]').click()""")
        self.assertIn("Compare Outside tool with...", self.browser.evaluate(
            tab, """document.querySelector('[role="dialog"]').innerText"""))
        self.browser.evaluate(tab, """document.querySelector('input[name="cw"]').click();
                                     document.querySelector('[data-act="cw-go"]').click()""")
        self.assertTrue(self.browser.evaluate(tab, """!!document.querySelector('.compare a[href="#/library/page/outside-tool"]')"""))

    def test_full_library_search_joins_an_unloaded_page_by_url_only(self):
        seed_display(Path(self.data))
        self.module.LIBRARY_LOADED = 0
        Path(self.library, "friendly.md").write_text(
            "---\ntitle: Friendly\nupstream_url: https://github.com/owner/repo2\n---\nFriendly utility\n")
        Path(self.library, "owner-repo3.md").write_text("---\ntitle: Friendly copy\n---\n")
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/search?q=friendly")
        self.assertNotIn(BROKEN, self.browser.drawn(tab))
        self.assertEqual(self.wait_for(lambda: self.browser.evaluate(tab, "SEARCH_UI.full"), "friendly"), "friendly")
        self.assertTrue(self.browser.evaluate(tab, "PAGES.has('owner-repo3') && !repo('owner-repo3')"))
        self.assertEqual(self.browser.evaluate(tab, "repo('owner/repo2').install_status"), "cloned")
        self.browser.evaluate(tab, "location.hash = '#/library/page/friendly'")
        text = self.browser.drawn(tab)
        for label in ("cloned", "Weekly substantive_update", "sparse-tree"):
            self.assertIn(label, text)

    def test_home_draws_with_a_library_refresh(self):
        text = self.page("home")
        self.assertNotIn(BROKEN, text)
        self.assertIn("3 repos added this morning", text)

    def test_home_draws_before_the_library_has_ever_been_refreshed(self):
        # A new install: the radar has run, but the library has no log of any refresh yet.
        os.remove(os.path.join(self.root, "wiki", "log.md"))
        text = self.page("home")
        self.assertNotIn(BROKEN, text)
        self.assertIn("No library refresh yet", text)

    def press(self, tab, key):
        self.browser.evaluate(tab, f"document.body.dispatchEvent(new KeyboardEvent('keydown', {{key: '{key}', bubbles: true}}))")

    def selected(self, tab):
        return self.browser.evaluate(tab, "TODAY_UI.sel")

    def wait_for(self, read, expected, wait=30):
        """What read() gives once it equals expected, or its last value when it never does."""
        deadline = time.monotonic() + wait
        value = read()
        while value != expected and time.monotonic() < deadline:
            time.sleep(0.1)
            value = read()
        return value

    def record(self, name):
        shown = self.radar.resolve_repo_marks(self.radar.load_outcomes(), name)
        return tuple(shown[axis] for axis in ("verdict", "want", "tried", "known"))

    def open_queue(self):
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=queue")
        text = self.browser.drawn(tab)
        self.assertNotIn(BROKEN, text)
        self.assertEqual(self.selected(tab), "owner/repo1")
        return tab, text

    def wait_js(self, tab, expression):
        self.assertTrue(self.wait_for(lambda: self.browser.evaluate(tab, "!!(" + expression + ")"), True, 6), expression)

    def test_defer_shortcut_and_clear_return_the_find_to_review(self):
        tab, _ = self.open_queue()
        self.press(tab, "D")
        self.browser.evaluate(tab, """$('[data-days="14"]').click(); $('#defer-reason').value = 'Later';
                                      $('[form="defer-form"]').click()""")
        self.wait_js(tab, "!marking && TODAY_UI.sel === 'old/one'")
        self.browser.evaluate(tab, "location.hash = '#/today?view=deferred'")
        self.wait_js(tab, "TODAY_UI.view === 'deferred' && TODAY_UI.sel === 'owner/repo1'")
        self.assertIn("Later", self.browser.drawn(tab))
        self.browser.evaluate(tab, """$('[data-act="defer-repo"]').click(); $('[data-act="defer-clear"]').click()""")
        self.wait_js(tab, "!marking && !TODAY_UI.sel")
        self.assertIn("owner/repo1", self.page("today?view=queue"))

    def test_route_review_and_complete_then_remove(self):
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, """$('[data-act="route-repo"]').click();
            $('#route-intent').value = 'send_to_review_queue';
            $('#route-intent').dispatchEvent(new Event('change', {bubbles:true}));
            $('#route-note').value = 'Check docs'; $('[form="route-form"]').click()""")
        self.wait_js(tab, "D.actions.length === 1")
        self.browser.evaluate(tab, "location.hash = '#/activity/actions'")
        self.wait_js(tab, "$('.action-row')")
        self.assertIn("Queue for deep review", self.browser.drawn(tab))
        self.assertIn("Check docs", self.browser.drawn(tab))
        self.browser.evaluate(tab, """$('[data-act="action-status"]').click()""")
        self.wait_js(tab, "D.actions[0].status === 'done'")
        self.assertIn("Reopen", self.browser.drawn(tab))
        self.browser.evaluate(tab, """$('[data-act="action-remove"]').click()""")
        self.wait_js(tab, "D.actions.length === 0")
        self.assertFalse(self.studio.state()["actions"])
        self.browser.evaluate(tab, """$('#toasts .toast .btn:not(.ghost)').click()""")
        self.wait_js(tab, "D.actions.length === 1 && D.actions[0].status === 'done'")

    def test_local_spike_sets_want_and_adds_idea_evidence_and_step(self):
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, """$('[data-act="route-repo"]').click();
            $('#route-idea').selectedIndex = 1; $('#route-note').value = 'Try offline';
            $('[form="route-form"]').click()""")
        self.wait_js(tab, "D.actions.length === 1 && !marking")
        self.assertTrue(self.record("owner/repo1")[1])
        self.assertTrue(self.browser.evaluate(tab, """ideaState(D.actions[0].idea_id).added.some(a => a.name === 'owner/repo1')
            && ideaState(D.actions[0].idea_id).tasks.some(t => t.text === 'Try offline')"""))

    def test_unloaded_members_and_drafts_survive_edit_and_route(self):
        members = ["page:outside", "owner/repo1", "gone/away"]
        saved = self.studio.upsert_comparison(dict(repos=members, relation="competes_with",
                                                  winner="gone/away", rationale="First"))["comparison"]
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, """$('[data-act="cmp-reopen"]').click()""")
        self.assertIn("currently unavailable", self.browser.evaluate(tab, "$('.compare').innerText"))
        self.browser.evaluate(tab, """$('#cmp-rationale').value = 'work in progress';
            $('[data-act="cmp-edit"]').click(); $('#cmp-rationale').value = 'Revised';
            $('[data-submit="cmp-save"] button').click()""")
        self.wait_js(tab, "D.comparisons[0].rationale === 'Revised'")
        record = self.studio.state()["comparisons"][0]
        self.assertEqual((record["repos"], record["winner"], record["id"]), (members, "gone/away", saved["id"]))
        self.assertEqual(self.browser.evaluate(tab, "$('#cmp-rationale').value"), "work in progress")
        self.browser.evaluate(tab, """$('[data-act="cmp-route"]').click(); $('[form="route-form"]').click()""")
        self.wait_js(tab, "D.actions.length === 1 && $('.compare')")
        self.assertIsNone(self.studio.state()["actions"][0]["url"])
        self.assertEqual(self.browser.evaluate(tab, "$('#cmp-rationale').value"), "work in progress")

    def test_edit_undo_restores_a_due_activity_watch(self):
        name = "owner/repo1"
        fields = dict(on_activity="any_push", baseline_pushed_at="2025-12-01")
        watch = self.radar.set_outcome_deferral(name, fields, now="2026-01-01T00:00:00Z")["deferral"]
        tab, text = self.open_queue()
        self.assertIn("Due for review", text)
        self.press(tab, "D")
        self.browser.evaluate(tab, """$('#defer-reason').value = 'Later'; $('[form="defer-form"]').click()""")
        self.wait_js(tab, "!marking && deferralOf('owner/repo1')?.state === 'active'")
        self.assertEqual(self.studio.marks()[name]["deferral"]["reason"], "Later")
        self.browser.evaluate(tab, "undoLast()")
        self.wait_js(tab, "!marking && deferralOf('owner/repo1')?.state === 'due'")
        self.assertEqual(self.studio.marks()[name]["deferral"], watch)

    def test_clear_undo_retains_due_watch_timestamps(self):
        name = "owner/repo1"
        watch = self.radar.set_outcome_deferral(name, {}, now="2026-01-01T00:00:00Z")["deferral"]
        tab, text = self.open_queue()
        self.assertIn("Due for review", text)
        self.browser.evaluate(tab, """$('[data-act="defer-repo"]').click(); $('[data-act="defer-clear"]').click()""")
        self.wait_js(tab, "!marking && !deferralOf('owner/repo1')")
        self.browser.evaluate(tab, "undoLast()")
        self.wait_js(tab, "!marking && deferralOf('owner/repo1')?.state === 'due'")
        self.assertEqual(self.studio.marks()[name]["deferral"], watch)

    def test_watch_only_repo_can_launch_comparison_and_return_to_its_detail(self):
        self.radar.set_outcome_deferral("un/listed", {})
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/library/repo/un/listed")
        self.assertIn("Compare with...", self.browser.drawn(tab))
        self.browser.evaluate(tab, """$('[data-act="compare-with"]').click()""")
        self.wait_js(tab, """$('input[name=cw][value="owner/repo1"]')""")
        self.browser.evaluate(tab, """$('input[name=cw][value="owner/repo1"]').click(); $('[data-act="cw-go"]').click()""")
        self.wait_js(tab, """$('.compare a[href="#/library/repo/un/listed"]')""")
        self.assertIn("Compare 2 repos", self.browser.evaluate(tab, "LAYER.modal.el.innerText"))
        self.browser.evaluate(tab, """$('.compare a[href="#/library/repo/un/listed"]').click()""")
        self.wait_js(tab, """!$('.compare') && !repo('un/listed') && $('main h1').textContent === 'un/listed'""")

    def test_watch_only_repo_can_be_added_once_to_idea_evidence_and_opened_on_map(self):
        self.radar.set_outcome_deferral("un/listed", {})
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/library/repo/un/listed")
        self.assertIn("Add to idea", self.browser.drawn(tab))
        add = """$('[data-act="add-idea"]').click(); $('[data-act="idea-add"]').click()"""
        self.browser.evaluate(tab, add)
        self.browser.evaluate(tab, add)
        self.assertIn("Already in ", self.browser.evaluate(tab, "$('#toasts').innerText"))
        added = self.browser.evaluate(tab, "ideaState(ideasOrdered()[0].id).added")
        self.assertEqual([item["name"] for item in added], ["un/listed"])
        self.assertEqual(added[0]["link"], "https://github.com/un/listed")
        self.browser.evaluate(tab, "location.hash = '#/ideas/' + ideasOrdered()[0].id + '/evidence'")
        self.wait_js(tab, """$('.ev-item a[data-peek="un/listed"][href="#/library/repo/un/listed"]')""")
        self.assertIn("your saved marks", self.browser.evaluate(tab, "$('main').innerText"))
        self.browser.evaluate(tab, "location.hash = '#/ideas/' + ideasOrdered()[0].id + '/map'")
        item = """$('[data-act="map-open"][data-name="un/listed"]')"""
        self.wait_js(tab, item)
        self.browser.evaluate(tab, item + ".click()")
        self.wait_js(tab, "!$('#peek').hidden && $('#peek').innerText.includes('un/listed')")

    def test_same_title_library_pages_have_distinct_idea_evidence_links(self):
        for slug in ("notes-a", "notes-b"):
            Path(self.library, slug + ".md").write_text(
                f"---\ntitle: Notes\nupstream_url: https://gitlab.com/sample/{slug}\n---\n{slug} details.\n")
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/library/page/notes-a")
        self.assertIn("notes-a details", self.browser.drawn(tab))
        add = """$('[data-act="add-idea"]').click(); $('[data-act="idea-add"]').click()"""
        self.browser.evaluate(tab, add)
        self.assertIn("In your ideas:", self.browser.evaluate(tab, "$('main').innerText"))
        self.browser.evaluate(tab, "location.hash = '#/library/page/notes-b'")
        self.wait_js(tab, """$('[data-act="add-idea"][data-name="notes-b"]')""")
        self.assertNotIn("In your ideas:", self.browser.evaluate(tab, "$('main').innerText"))
        self.browser.evaluate(tab, """$('[data-act="route-repo"]').click();
            $('#route-idea').value = ideasOrdered()[0].id; $('[form="route-form"]').click()""")
        self.wait_js(tab, "D.actions.some(a => a.intent === 'adoption_spike' && a.target === 'notes-b')")
        pages = self.browser.evaluate(tab, "ideaState(ideasOrdered()[0].id).added.map(e => e.page)")
        self.assertEqual(pages, ["notes-a", "notes-b"])
        self.browser.evaluate(tab, "location.hash = '#/ideas/' + ideasOrdered()[0].id + '/evidence'")
        self.wait_js(tab, """$('.ev-item a[data-peek="notes-b"]')""")
        links = self.browser.evaluate(tab, """$$('.ev-item a').filter(a => a.textContent === 'Notes').map(a => a.hash)""")
        self.assertCountEqual(links, ["#/library/page/notes-a", "#/library/page/notes-b"])

    def test_renamed_watch_uses_old_measurements_in_detail_and_agent_until_polled(self):
        from contextlib import closing
        from unittest.mock import patch
        from gitradar_signals_core import open_writer

        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            db.execute("""INSERT INTO repo_signals
                          (repo_norm, lineage_kind, canonical_repo, canonical_display_name, readiness_score, pushed_at)
                          VALUES ('old/tool', 'renamed_or_transferred', 'new/tool', 'New/Tool', 77, '2026-12-05T00:00:00Z')""")
            db.commit()
        cache = self.module.scan_local_installs([])
        cache["repos"]["new/tool"] = {"status": "cloned", "source_kind": "git_remote", "count": 1}
        cache["stats"]["cloned"] = 1
        self.module.write_installs_cache(Path(self.data, "local-installs.json"), cache)
        self.radar.set_outcome_deferral("new/tool", {"on_activity": "any_push"}, now="2026-12-01T00:00:00Z")
        agent = self.server.RequestHandlerClass.agent
        with patch.object(self.module.Agent, "status", return_value={"ready": True}), \
                patch.object(agent, "ask", return_value={"html": "<p>Received</p>"}) as ask:
            tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/library/repo/new/tool")
            text = self.browser.drawn(tab)
            self.assertIn("New/Tool", text)
            self.assertIn("Readiness 77", text)
            self.assertIn("cloned", self.browser.evaluate(tab, "$('.signals').innerText"))
            self.assertIn("Due for review", text)
            self.assertNotIn("Moved to", text)
            self.browser.evaluate(tab, """$('[data-act="ask-repo"]').click(); $('[data-act="agent-ask"]').click()""")
            self.wait_js(tab, "$('#agent-log').innerText.includes('Received')")
            repo = ask.call_args.args[2]["repo"]
        self.assertEqual(repo["name"], "New/Tool")
        self.assertEqual(repo["readiness_score"], 77)
        self.assertEqual(repo["install_status"], "cloned")
        self.assertNotIn("install_source", repo)
        self.assertEqual(repo["pushed"], "2026-12-05T00:00:00Z")
        self.assertEqual(repo["deferral"]["state"], "due")
        self.assertNotIn("canonical_repo", repo)
        self.browser.evaluate(tab, """$('[data-act="agent-close"]').click(); $('[data-act="defer-repo"]').click();
            $('#defer-reason').value = 'Wait for another push'; $('[form="defer-form"]').click()""")
        self.wait_js(tab, "!marking && deferralOf('new/tool')?.state === 'active'")
        watch = self.studio.marks()["new/tool"]["deferral"]
        self.assertEqual(watch["baseline_pushed_at"], repo["pushed"])

    def test_ask_about_comparison_sends_public_watch_signals_only(self):
        from contextlib import closing
        from unittest.mock import patch
        from gitradar_signals_core import open_writer

        name = "un/listed"
        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            db.execute("""INSERT INTO repo_signals
                          (repo_norm, vitality_tier, readiness_score, platform_fit, caution_flags_json)
                          VALUES (?, 'maintained', 73, 'linux-or-wsl', '["sparse-tree"]')""", (name,))
            db.commit()
        cache = self.module.scan_local_installs([])
        cache["repos"][name] = {"status": "cloned", "source_kind": "git_remote", "count": 1}
        cache["stats"]["cloned"] = 1
        self.module.write_installs_cache(Path(self.data, "local-installs.json"), cache)
        self.radar.set_outcome_note(name, "Private memo")
        self.radar.set_outcome_deferral(name, dict(until="2000-01-01", reason="Private reminder"))

        agent = self.server.RequestHandlerClass.agent
        with patch.object(self.module.Agent, "status", return_value={"ready": True}), \
                patch.object(agent, "ask", return_value={"html": "<p>Received</p>"}) as ask:
            tab, _ = self.open_queue()
            self.assertEqual(self.browser.evaluate(tab, "D.deferredSignals['un/listed'].install_source"), "git_remote")
            self.browser.evaluate(tab, """openCompare(['un/listed', 'owner/repo1']);
                $('[data-act="cmp-ask"]').click(); $('[data-act="agent-ask"]').click()""")
            self.wait_js(tab, "$('#agent-log').innerText.includes('Received')")
            ask.assert_called_once()
            question, scope, context = ask.call_args.args

        watched, other = context["repos"]
        self.assertEqual((watched["name"], other["name"]), (name, "owner/repo1"))
        self.assertEqual(watched["vitality_tier"], "maintained")
        self.assertEqual(watched["readiness_score"], 73)
        self.assertEqual(watched["platform_fit"], "linux-or-wsl")
        self.assertEqual(watched["caution_flags"], ["sparse-tree"])
        self.assertEqual(watched["install_status"], "cloned")
        self.assertEqual(watched["deferral"], dict(state="due", until="2000-01-01", on_activity="none",
                                                   reasons=["date_reached"]))
        payload = json.dumps([question, scope, context])
        for private in ("Private memo", "Private reminder", "git_remote", '"note"', '"reason"', '"install_source"'):
            self.assertNotIn(private, payload)

    def test_conflicting_edit_requires_confirmation_for_the_selected_relation(self):
        pair = ["owner/repo1", "old/one"]
        a = self.studio.upsert_comparison(dict(repos=pair, relation="competes_with", rationale="First"))["comparison"]
        b = self.studio.upsert_comparison(dict(repos=pair, relation="complements", rationale="Second"))["comparison"]
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, """openCompare(['owner/repo1', 'old/one']);
            $('[data-act="cmp-edit"]').click();
            $('#cmp-relation').value = 'competes_with';
            $('#cmp-relation').dispatchEvent(new Event('change', {bubbles:true}));
            $('#cmp-rationale').value = 'Revised'""")
        save = """$('[data-submit="cmp-save"] button')"""
        for attempt in range(2):
            self.browser.evaluate(tab, save + ".click()")
            self.wait_js(tab, save + ".textContent === 'Replace existing rationale'")
            self.assertIn("Another saved rationale", self.browser.evaluate(tab, "LAYER.modal.el.innerText"))
            self.assertEqual(self.studio.state()["comparisons"], [b, a])
            if attempt == 0:
                self.browser.evaluate(tab, """$('#cmp-winner').value = 'old/one';
                    $('#cmp-winner').dispatchEvent(new Event('change', {bubbles:true}))""")
                self.wait_js(tab, save + ".textContent === 'Save rationale' && $('#cmp-conflict').hidden")
        self.browser.evaluate(tab, save + ".click()")
        self.wait_js(tab, "D.comparisons.length === 1")
        result, = self.studio.state()["comparisons"]
        self.assertEqual((result["id"], result["rationale"], result["winner"]), (b["id"], "Revised", "old/one"))

    def test_compare_provenance_and_saved_direction_survive_reload(self):
        tab, _ = self.open_queue()
        self.browser.evaluate(tab, "openCompare(['owner/repo1', 'old/one'])")
        for tier in ("upstream_fact", "llm_derived", "human_curated"):
            self.assertTrue(self.browser.evaluate(tab, f"""!!$('.compare td [data-provenance="{tier}"]')"""))
        self.browser.evaluate(tab, """$('#cmp-relation').value = 'supersedes';
            $('#cmp-relation').dispatchEvent(new Event('change', {bubbles:true}));
            $('#cmp-rationale').value = 'Fewer dependencies'; $('[data-submit="cmp-save"] button').click()""")
        self.wait_js(tab, "$('#cmp-saved').innerText.includes('Fewer dependencies')")
        self.browser.evaluate(tab, """$('[data-act="cmp-delete"]').click()""")
        self.wait_js(tab, "D.comparisons.length === 0")
        self.browser.evaluate(tab, """$('#toasts .toast .btn:not(.ghost)').click()""")
        self.wait_js(tab, "D.comparisons.length === 1")
        self.browser.evaluate(tab, """$('[data-act="cmp-route"]').click(); $('[form="route-form"]').click()""")
        self.wait_js(tab, "D.actions[0]?.intent === 'compare_against_existing' && $('.compare')")
        text = self.page("library/page/owner-repo1")
        for expected in ("Saved trade-offs", "owner/repo1 supersedes old/one", "Fewer dependencies", "Reopen comparison"):
            self.assertIn(expected, text)

    def test_private_text_is_inert_in_details_comparison_and_activity(self):
        attack = '</script><img src=x onerror="window.hit=1">'
        name = "owner/repo1"
        self.studio.change_mark(dict(name=name, deferral=dict(until="2099-12-31", reason=attack)))
        self.studio.upsert_action(dict(intent="send_to_review_queue", target=name, note=attack))
        self.studio.upsert_comparison(dict(repos=[name, "old/one"], relation="complements", rationale=attack))
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=deferred")
        self.assertGreaterEqual(self.browser.drawn(tab).count(attack), 2)
        self.browser.evaluate(tab, """$('[data-act="cmp-reopen"]').click()""")
        self.assertIn(attack, self.browser.evaluate(tab, "$('#cmp-saved').textContent"))
        self.assertTrue(self.browser.evaluate(tab, "window.hit === undefined && !$('img[onerror]')"))
        self.browser.evaluate(tab, "closeModal(); location.hash = '#/activity/actions'")
        self.wait_js(tab, "$('.action-row')")
        self.assertIn(attack, self.browser.drawn(tab))
        self.assertTrue(self.browser.evaluate(tab, "window.hit === undefined && !$('img[onerror]')"))

    def test_the_discovery_views_are_offered_and_draw(self):
        _, text = self.open_queue()
        for name in ("New discoveries", "Review queue", "Want to try", "All discoveries"):
            self.assertIn(name, text)
        for view in ("new", "want", "all"):
            with self.subTest(view=view):
                self.assertNotIn(BROKEN, self.page(f"today?view={view}"))

    def test_the_five_keys_mark_the_selected_repo_and_only_a_settled_row_leaves_the_queue(self):
        tab, _ = self.open_queue()
        self.press(tab, "3")
        self.press(tab, "4")
        self.assertEqual(self.selected(tab), "owner/repo1")
        self.press(tab, "1")
        self.assertEqual(self.wait_for(lambda: self.record("owner/repo1"), ("useful", True, True, False)),
                         ("useful", True, True, False))
        self.assertEqual(self.selected(tab), "old/one")
        self.press(tab, "5")
        self.assertEqual(self.wait_for(lambda: self.record("old/one"), (None, False, False, True)),
                         (None, False, False, True))

    def test_undo_takes_back_only_the_last_axis(self):
        tab, _ = self.open_queue()
        self.press(tab, "3")
        self.press(tab, "2")
        self.wait_for(lambda: self.record("owner/repo1"), ("irrelevant", True, False, False))
        self.press(tab, "u")
        self.assertEqual(self.wait_for(lambda: self.record("owner/repo1"), (None, True, False, False)),
                         (None, True, False, False))
        self.assertEqual(self.selected(tab), "owner/repo1")

    def test_a_mark_that_cannot_be_saved_is_taken_back_with_its_row(self):
        path = os.path.join(self.data, "outcomes.json")
        tab, _ = self.open_queue()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{damaged")
        self.press(tab, "1")
        self.assertEqual(self.wait_for(lambda: self.selected(tab), "owner/repo1"), "owner/repo1")
        self.wait_for(lambda: self.browser.evaluate(tab, "marksOf('owner/repo1').verdict"), None)
        self.assertIsNone(self.browser.evaluate(tab, "marksOf('owner/repo1').verdict"))
        self.assertIn("Could not save the mark", self.browser.evaluate(tab, "document.querySelector('#toasts').innerText"))
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{damaged")

    def test_a_note_is_drawn_as_text_on_every_page_that_shows_it(self):
        note = "</script><!--<script><img src=x onerror=window.hit=1>"
        self.radar.set_outcome_note("owner/repo1", note)
        for route in ("today?view=all&sel=owner%2Frepo1", "library/page/owner-repo1", "activity/marks", "search?q=onerror"):
            with self.subTest(route=route):
                tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/{route}")
                self.assertNotIn(BROKEN, self.browser.drawn(tab))
                self.assertIsNone(self.browser.evaluate(tab, "window.hit"))
                shown = self.browser.evaluate(
                    tab, "document.querySelector('main').innerText"
                         " + [...document.querySelectorAll('main textarea')].map(t => t.value).join('')")
                self.assertIn(note, shown)

    def test_every_page_draws_before_the_library_has_ever_been_refreshed(self):
        os.remove(os.path.join(self.root, "wiki", "log.md"))
        for route in ("today", "ideas", "library", "search", "collections", "interests", "activity", "settings"):
            with self.subTest(route=route):
                self.assertNotIn(BROKEN, self.page(route))

    def test_effects_mode_persists_and_today_row_selection_updates_pane_in_place(self):
        tab = self.browser.open(f"http://127.0.0.1:{self.port}/#/today?view=all")
        self.assertNotIn(BROKEN, self.browser.drawn(tab))
        self.assertEqual(self.browser.evaluate(tab, "document.documentElement.dataset.effects"), "full")
        self.assertTrue(self.browser.evaluate(tab, "!!document.querySelector('#fx-bg')"))
        self.assertNotEqual(self.browser.evaluate(tab, "getComputedStyle(document.querySelector('#fx-bg')).display"), "none")

        second = self.browser.evaluate(tab, """(() => {
            window.__side = document.querySelector('#side');
            window.__list = document.querySelector('.today .list-body');
            const rows = [...document.querySelectorAll('.today .row[data-act="today-sel"]')];
            rows[1].click();
            return {
                name: rows[1].dataset.name,
                sel: TODAY_UI.sel,
                heading: document.querySelector('.today .pane h1').textContent,
                sameSide: window.__side === document.querySelector('#side'),
                sameList: window.__list === document.querySelector('.today .list-body'),
            };
        })()""")
        self.assertEqual(second["sel"], second["name"])
        self.assertEqual(second["heading"], second["name"])
        self.assertTrue(second["sameSide"])
        self.assertTrue(second["sameList"])

        self.browser.evaluate(tab, "location.hash = '#/settings/appearance'")
        text = self.browser.drawn(tab)
        self.assertIn("Visual effects", text)
        self.browser.evaluate(tab, "document.querySelector('button[data-act=\"set-effects\"][data-v=\"lite\"]').click()")
        self.assertEqual(self.browser.evaluate(tab, "document.documentElement.dataset.effects"), "lite")
        self.assertEqual(self.browser.evaluate(tab, "getComputedStyle(document.querySelector('#fx-bg')).display"), "none")
        self.assertEqual(self.browser.evaluate(tab, "getComputedStyle(document.querySelector('#side')).backdropFilter"), "none")
        self.assertEqual(
            self.wait_for(lambda: self.studio.state().get("studio", {}).get("settings", {}).get("effects"), "lite"),
            "lite",
        )


@unittest.skipUnless(CHROME, "no Chrome or Chromium found; set CHROME to run the page tests")
class SandboxedFrameTests(StudioCase):
    """The studio inside a sandboxed frame, as Hermes Desktop shows it (the SDK's SandboxedFrame gives
    the page an opaque origin and allows scripts and forms only)."""

    def setUp(self):
        super().setUp()
        self.server = self.module.make_server(self.studio, 0, token="tok")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.browser = Browser(CHROME)
        self.addCleanup(self.browser.close)
        # The page around the frame is served from this machine too, as the desktop app is local: Chrome
        # refuses to let a page that is not local (a data: URL, a website) frame a loopback address.
        parent = ("<!doctype html><body style=margin:0><script>window.asked=[];"
                  "addEventListener('message', e => asked.push(e.data))</script>"
                  f"<iframe sandbox='allow-scripts allow-forms' style='width:1280px;height:800px;border:0' "
                  f"src='http://127.0.0.1:{self.port}/#/today'></iframe>").encode()

        class Parent(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(parent)))
                self.end_headers()
                self.wfile.write(parent)

            def log_message(self, format, *args):  # noqa: A002 - quiet
                pass

        around = ThreadingHTTPServer(("127.0.0.1", 0), Parent)
        threading.Thread(target=around.serve_forever, daemon=True).start()
        self.addCleanup(around.server_close)
        self.addCleanup(around.shutdown)
        self.tab = self.browser.open(f"http://127.0.0.1:{around.server_address[1]}/")
        self.frame = self.browser.frame_context(self.tab)

    def test_the_studio_draws_inside_the_sandbox(self):
        text = self.browser.drawn(self.tab, self.frame)
        self.assertNotIn(BROKEN, text)
        self.assertIn("owner/repo1", text)

    def test_embedded_frame_defaults_to_lite_effects_without_shader_or_blur(self):
        self.browser.drawn(self.tab, self.frame)
        self.assertEqual(self.browser.evaluate(self.tab, "document.documentElement.dataset.effects", self.frame), "lite")
        self.assertIsNone(self.browser.evaluate(self.tab, "document.querySelector('#fx-bg')", self.frame))
        self.assertEqual(
            self.browser.evaluate(self.tab, "getComputedStyle(document.querySelector('#side')).backdropFilter", self.frame),
            "none",
        )
        self.browser.evaluate(self.tab, "location.hash = '#/home'", self.frame)
        deadline = time.monotonic() + 10
        kpis = 0
        while time.monotonic() < deadline and kpis != 4:
            kpis = self.browser.evaluate(self.tab, "document.querySelectorAll('.fx-kpi').length", self.frame) or 0
            time.sleep(0.1)
        self.assertEqual(kpis, 4)
        self.assertIsNone(self.browser.evaluate(self.tab, "document.querySelector('#fx-bg')", self.frame))

    def test_a_mark_made_inside_the_sandbox_reaches_the_server(self):
        self.browser.drawn(self.tab, self.frame)
        self.browser.evaluate(self.tab, "[...document.querySelectorAll('button.markbtn')]"
                                        ".find(b => /Useful/.test(b.innerText)).click()", self.frame)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self.studio.marks():
            time.sleep(0.25)
        self.assertEqual(self.studio.marks().get("owner/repo1", {}).get("verdict"), "useful")

    def test_a_new_tab_link_asks_the_page_around_it_to_open_it(self):
        self.browser.drawn(self.tab, self.frame)
        url = self.browser.evaluate(self.tab, "(() => { const a = document.querySelector('a[target=\"_blank\"]');"
                                              " a.click(); return a.href })()", self.frame)
        self.assertTrue(url.startswith("https://"), url)
        deadline = time.monotonic() + 5
        asked = []
        while time.monotonic() < deadline and not asked:
            asked = self.browser.evaluate(self.tab, "window.asked") or []
            time.sleep(0.1)
        self.assertEqual(asked, [{"type": "gitradar-studio:open", "url": url}])


if __name__ == "__main__":
    unittest.main()
