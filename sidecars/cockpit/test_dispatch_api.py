import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
from threading import Thread
from unittest.mock import patch

import dispatch_api
import dispatch_policy
import server
from test_dispatch_policy import DispatchFixture


class DispatchAPITests(DispatchFixture):
    def setUp(self):
        super().setUp()
        html = self.root / "index.html"
        html.write_bytes(b"<meta content='__CSRF_TOKEN__'><span>__UI_VERSION__</span>")
        patches = (
            patch.object(server, "STATE_FILE", self.state_path), patch.object(server, "INDEX_HTML_FILE", html),
            patch.object(server, "_HTML_CACHE", None), patch.object(server, "_touch_ui_activity"),
            patch.object(dispatch_api, "_STATIC_DIR", self.root),
            patch.object(dispatch_policy.shutil, "which", side_effect=lambda exe: exe if exe in ("sa-agy", "agy", "sa-codex", "codex") else None),
        )
        for context in patches:
            context.start()
            self.addCleanup(context.stop)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.StatuslineHandler)
        self.port = srv.server_port
        self.start_server(srv)
        self.headers = {"Host": f"localhost:{self.port}", "Origin": f"http://localhost:{self.port}",
                        "Content-Type": "application/json", "X-Cockpit-CSRF": dispatch_api.get_csrf_token()}

    def start_server(self, srv):
        thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def request(self, method, route, body=None, headers=None, extra_headers=None):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        try:
            if extra_headers:
                client.putrequest(method, route, skip_host=True)
                for key, value in [*(headers or {}).items(), *extra_headers]:
                    client.putheader(key, value)
                client.endheaders(body)
            else:
                client.request(method, route, body=body, headers=headers or {})
            res = client.getresponse()
            data = res.read()
            mime = res.getheader("Content-Type")
            return res.status, json.loads(data) if data and mime.startswith("application/json") else data, mime
        finally:
            client.close()

    def test_get_resolved_policy_capabilities_and_token_injection(self):
        status, capabilities, _ = self.request("GET", "/api/dispatch-capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(capabilities["available_engines"], ["agy", "codex"])
        self.assertEqual(set(capabilities), {"available_engines", "models"})
        status, raw, _ = self.request("GET", "/api/dispatch-policy")
        self.assertEqual(status, 200)
        self.assertFalse(raw["exists"])
        self.assertNotIn("resolved", raw)
        status, body, _ = self.request("GET", "/api/dispatch-policy?resolve=1")
        self.assertEqual(status, 200)
        self.assertEqual(body["policy"]["revision"], 1)
        self.assertEqual(body["capabilities"], capabilities)
        self.assertEqual((body["resolved"]["deep"]["channel"], body["resolved"]["deep"]["reason"]),
                         ("invoke_subagent", "primary"))
        status, html, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.headers["X-Cockpit-CSRF"].encode(), html)
        self.assertNotIn(b"__CSRF_TOKEN__", html)

    def test_save_stale_conflict_and_reset(self):
        p = dict(dispatch_policy.default_policy(), enabled=False)
        status, body, _ = self.request("POST", "/api/dispatch-policy", p, self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(body["policy"], dict(p, revision=2))
        self.assertEqual(json.loads(self.policy_path.read_text()), body["policy"])
        self.assertEqual(self.request("POST", "/api/dispatch-policy", p, self.headers)[0], 409)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 1}, self.headers)[0], 409)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 2},
                                      dict(self.headers, Origin="plugin://agy-cockpit"))[1]["policy"],
                         dict(dispatch_policy.default_policy(), revision=3))

    def test_inherited_listener_without_server_port_can_write(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.port = listener.getsockname()[1]
            with patch.dict(os.environ, {"STATUSLINE_LISTEN_FD": str(os.dup(listener.fileno()))}):
                inherited = server._create_server(self.port)
        self.start_server(inherited)
        self.assertFalse(hasattr(inherited, "server_port"))
        host = f"127.0.0.1:{self.port}"
        headers = dict(self.headers, Host=host, Origin=f"http://{host}")
        for revision in (1, 2, 3):
            if revision == 2:
                inherited.server_address = ("127.0.0.1", 0)
            elif revision == 3:
                del inherited.server_address
            self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": revision}, headers)[0], 200)

    def test_csrf_rotation_changes_version_and_renders_new_token(self):
        old_version = server._current_ui_version()
        with patch.object(dispatch_api, "_CSRF_TOKEN", "replacement-token"):
            new_version = server._current_ui_version()
            self.assertNotEqual(new_version, old_version)
            status, html, _ = self.request("GET", "/")
            self.assertEqual(status, 200)
            self.assertIn(str(new_version).encode(), html)
            self.assertIn(b"replacement-token", html)
            self.assertNotIn(self.headers["X-Cockpit-CSRF"].encode(), html)
            route = "/api/dispatch-policy/reset"
            self.assertEqual(self.request("POST", route, {"revision": 1}, self.headers)[0], 403)
            headers = {**self.headers, "X-Cockpit-CSRF": "replacement-token"}
            self.assertEqual(self.request("POST", route, {"revision": 1}, headers)[0], 200)

    def test_api_uses_policy_environment_override_for_read_save_and_reset(self):
        target = self.root / "override" / "policy.json"
        with patch.dict(os.environ, {"SA_DISPATCH_POLICY_PATH": str(target)}):
            route = "/api/dispatch-policy"
            p = dispatch_policy.default_policy()
            self.assertEqual(self.request("POST", route, p, self.headers)[0], 200)
            self.assertTrue(target.is_file())
            self.assertEqual(self.request("GET", route)[1]["policy"]["revision"], 2)
            self.assertEqual(self.request("POST", route + "/reset", {"revision": 2}, self.headers)[0], 200)
        self.assertFalse(self.policy_path.exists())

    def test_degraded_disk_is_gettable_but_not_writable(self):
        self.policy_path.write_text('{"schema_version": 2}')
        status, body, _ = self.request("GET", "/api/dispatch-policy?resolve=1")
        self.assertEqual(status, 200)
        self.assertTrue(body["degraded"])
        self.assertTrue(body["read_only_warning"])
        for role, item in body["resolved"].items():
            self.assertEqual(item["mode"], "degraded", role)
            self.assertEqual(item["reason"], "policy_corrupted", role)
        for path, payload in (("/api/dispatch-policy", body["policy"]), ("/api/dispatch-policy/reset", {"revision": 1})):
            self.assertEqual(self.request("POST", path, payload, self.headers)[0], 409)
        self.assertEqual(self.policy_path.read_text(), '{"schema_version": 2}')

    def test_resolved_policy_uses_single_degraded_snapshot_after_disk_recovers(self):
        self.policy_path.write_text("{")
        load_policy = dispatch_policy.load_policy

        def load_then_recover(path):
            snapshot = load_policy(path)
            self.policy_path.write_text(json.dumps(dispatch_policy.default_policy()))
            return snapshot

        with patch.object(dispatch_policy, "load_policy", side_effect=load_then_recover) as load:
            status, body, _ = self.request("GET", "/api/dispatch-policy?resolve=1")
        load.assert_called_once_with(self.policy_path)
        self.assertEqual(status, 200)
        self.assertTrue(body["degraded"])
        self.assertFalse(load_policy(self.policy_path)["degraded"])
        self.assertEqual(body["resolved"], {
            role: dict(mode="degraded", channel="direct", read_only=read_only, degraded=True,
                       reason="policy_corrupted", warning=body["read_only_warning"])
            for role, read_only in dispatch_policy.ROLE_READ_ONLY.items()
        })

    def test_rejects_missing_incorrect_csrf_and_nonexact_origins(self):
        for key, value in (
            ("X-Cockpit-CSRF", None), ("X-Cockpit-CSRF", "invalid"), ("X-Cockpit-CSRF", "令牌".encode()),
            ("Origin", None), ("Origin", "null"), ("Origin", "http://localhost"),
            ("Origin", f"http://localhost:{self.port + 1}"), ("Origin", f"http://127.0.0.2:{self.port}"),
            ("Origin", f"http://localhost:{self.port}/"), ("Origin", f"http://user@localhost:{self.port}"),
            ("Origin", f"http://localhost:{self.port}?q=1"), ("Origin", "plugin://other"),
            ("Origin", "plugin://agy-cockpit/"), ("Origin", "http://["),
        ):
            with self.subTest(key=key, value=value):
                headers = dict(self.headers)
                if value is None:
                    del headers[key]
                else:
                    headers[key] = value
                for path in ("/api/dispatch-policy", "/api/dispatch-policy/reset"):
                    self.assertEqual(self.request("POST", path, {"revision": 1}, headers)[0], 403)
        self.assertFalse(self.policy_path.exists())

    def test_allows_exact_ipv4_ipv6_and_localhost(self):
        for revision, name in enumerate(("127.0.0.1", "[::1]", "localhost"), start=1):
            host = f"{name}:{self.port}"
            self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": revision},
                                          dict(self.headers, Host=host, Origin=f"http://{host}"))[0], 200)

    def test_allows_antigravity_sidecar_plugin_origin_with_loopback_host(self):
        plugin_origin = f"plugin://agy-cockpit--cockpit-{self.port}"
        for revision, host in enumerate((f"127.0.0.1:{self.port}", "127.0.0.1", "localhost"), start=1):
            self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": revision},
                                          dict(self.headers, Host=host, Origin=plugin_origin))[0], 200)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 4},
                                      dict(self.headers, Host="127.0.0.1", Origin=f"plugin://agy-cockpit--cockpit-{self.port + 1}"))[0], 403)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 4},
                                      dict(self.headers, Host="evil.example", Origin=plugin_origin))[0], 403)

    def test_allows_antigravity_proxied_plugin_request_without_origin(self):
        plugin_origin = f"plugin://agy-cockpit--cockpit-{self.port}"
        base = {k: v for k, v in self.headers.items() if k != "Origin"}
        proxy_headers = {**base, "Host": f"localhost:{self.port + 5}", "X-Cockpit-Plugin-Origin": plugin_origin}
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 1}, proxy_headers)[0], 200)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 2},
                                      dict(proxy_headers, **{"X-Cockpit-Plugin-Origin": "plugin://agy-cockpit"}))[0], 200)
        for bad in (
            {**proxy_headers, "X-Cockpit-Plugin-Origin": f"plugin://agy-cockpit--cockpit-{self.port + 1}"},
            {**proxy_headers, "Host": "evil.example"},
            {**proxy_headers, "Origin": "https://evil.example"},
            {**proxy_headers, "X-Cockpit-CSRF": "wrong"},
        ):
            self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 3}, bad)[0], 403)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", b'{"revision":3}',
                                      {**proxy_headers, "Content-Length": "14"},
                                      extra_headers=[("Host", f"localhost:{self.port + 5}")])[0], 403)
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", b'{"revision":3}',
                                      {**proxy_headers, "Content-Length": "14"},
                                      extra_headers=[("Origin", "https://evil.example"), ("Origin", "https://evil2.example")])[0], 403)

    def test_ipv4_host_rejects_ipv6_https_and_mismatched_port_origins(self):
        host = f"127.0.0.1:{self.port}"
        for origin in (f"http://[::1]:{self.port}", f"https://{host}", f"http://127.0.0.1:{self.port + 1}",
                       f"http://localhost:{self.port}"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 1},
                                              dict(self.headers, Host=host, Origin=origin))[0], 403)
        self.assertFalse(self.policy_path.exists())

    def test_rejects_invalid_or_duplicate_host_even_for_webview(self):
        route = "/api/dispatch-policy/reset"
        headers = dict(self.headers, Origin="plugin://agy-cockpit", **{"Content-Length": "14"})
        for host in ("localhost", f"localhost:{self.port + 1}", f"127.0.0.2:{self.port}",
                     f"user@localhost:{self.port}", "[invalid"):
            with self.subTest(host=host):
                self.assertEqual(self.request("POST", route, b'{"revision":1}', dict(headers, Host=host))[0], 403)
        self.assertEqual(self.request("POST", route, b'{"revision":1}', headers,
                                      extra_headers=[("Host", self.headers["Host"])])[0], 403)
        del headers["Host"]
        self.assertEqual(self.request("POST", route, b'{"revision":1}', headers,
                                      extra_headers=[("Accept", "*/*")])[0], 403)
        self.assertFalse(self.policy_path.exists())

    def test_rejects_non_json_duplicate_keys_and_illegal_policy(self):
        original = dispatch_policy.default_policy()
        for body in (dict(original, command="forbidden"), b'{"revision":1,"revision":2}', b'[]', b'\xff',
                     b'{"roles":{"scout":1,"scout":2}}', b'{', b'{"revision": true}'):
            with self.subTest(body=str(body)[:45]):
                self.assertEqual(self.request("POST", "/api/dispatch-policy", body, self.headers)[0], 400)
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            status, reply, _ = self.request("POST", "/api/dispatch-policy/reset",
                                           b'{"revision":' + constant + b'}', self.headers)
            self.assertEqual(status, 400)
            self.assertIn("invalid JSON constant", reply["error"])
        self.assertEqual(self.request("POST", "/api/dispatch-policy/reset", {"revision": 1, "unknown": 1}, self.headers)[0], 400)
        self.assertFalse(self.policy_path.exists())

    def test_rejects_invalid_framing_before_read(self):
        for overrides in ({"Content-Type": "application/json; charset=utf-8"}, {"Content-Length": "0"},
                          {"Content-Length": "65537"}, {"Content-Length": "+10"},
                          {"Transfer-Encoding": "chunked"}, {"Transfer-Encoding": ""}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.request("POST", "/api/dispatch-policy", b'{}', {**self.headers, **overrides})[0], 400)
        headers = {**self.headers, "Content-Length": "2"}
        for duplicate, value, status in (("Content-Length", "2", 400), ("Content-Type", "application/json", 400),
                                         ("Origin", self.headers["Origin"], 403),
                                         ("X-Cockpit-CSRF", self.headers["X-Cockpit-CSRF"], 403)):
            self.assertEqual(self.request("POST", "/api/dispatch-policy", b'{}', headers,
                                          extra_headers=[(duplicate, value)])[0], status)

    def test_static_assets_exact_whitelist_and_missing_file(self):
        for suffix, mime in (("js", "text/javascript"), ("css", "text/css")):
            path = f"/static/dispatch_drawer.{suffix}"
            self.assertEqual(self.request("GET", path)[0], 404)
            (self.root / f"dispatch_drawer.{suffix}").write_bytes(b"test asset")
            res = self.request("GET", f"{path}?version=1")
            self.assertEqual(res, (200, b"test asset", mime + "; charset=utf-8"))
            self.assertEqual(self.request("HEAD", path)[1], b"")
            self.assertEqual(self.request("POST", path, headers=self.headers)[0], 405)
        for path in ("/static/dispatch_drawer.txt",
                     "/static/dispatch_drawer.js/../../index.html", "/static/dispatch_drawer.js%2f..",
                     "/static/dispatch_drawer.js;variant", "/static/%64ispatch_drawer.js",
                     "/api/dispatch-unknown", "/api/dispatch-policy;variant"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_dispatch_drawer_serves_real_assets(self):
        assets = Path(__file__).resolve().parent
        with patch.object(dispatch_api, "_STATIC_DIR", assets):
            for path in ("/static/server.py", "/static/../server.py"):
                self.assertEqual(self.request("GET", path)[0], 404, path)
            for name, mime in (("dispatch_drawer.catalog.js", "text/javascript"),
                               ("dispatch_drawer.js", "text/javascript"),
                               ("dispatch_drawer.css", "text/css")):
                status, body, content_type = self.request("GET", f"/static/{name}?v=1")
                self.assertEqual(status, 200, name)
                self.assertEqual(content_type, mime + "; charset=utf-8")
                self.assertEqual(body, (assets / name).read_bytes())

    def test_drawer_switches_agy_channels_and_saves_swarm_only_when_configured(self):
        assets = Path(__file__).resolve().parent
        policy = dispatch_policy.default_policy()
        # An ACP Flash seat must not consume the native Flash slot in the add-seat pool.
        policy["roles"]["panel"]["seats"][-1] = dict(channel="cli", engine="agy", model="flash", effort="high", enabled=True)
        swarm = dispatch_policy._target("agy", "neon", "high", channel="swarm", enabled=False)
        policy["roles"]["panel"]["seats"].append(swarm)
        policy["fallbacks"]["agy:flash"] = [swarm]
        script = r"""
const assert = require('node:assert/strict');
const { join } = require('node:path');
let policy = JSON.parse(process.argv[2]);
const posts = [];
class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}}); }
  setAttribute(key, value) { this[key] = value; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  addEventListener(key, listener) { this.handlers[key] = listener; }
  get textContent() { return this.children.map(k => k.textContent ?? k).join(''); }
  set textContent(value) { this.replaceChildren(value); }
  click() { this.handlers.click({ stopPropagation() {} }); }
  showModal() { this.open = true; }
  focus() {}
}
const trigger = new Element('button'), body = new Element('body');
global.document = { body, createElement: tag => new Element(tag), querySelector: () => null,
  getElementById: id => id === 'dispatchSettingsBtn' ? trigger : null };
global.location = { search: '', protocol: 'http:' };
global.window = { location };
global.setTimeout = () => 0;
global.fetch = async (url, opts) => {
  if (opts.method === 'POST') {
    assert.equal(url, '/api/dispatch-policy');
    const payload = JSON.parse(opts.body);
    posts.push(payload);
    policy = { ...payload, revision: policy.revision + 1 };
  }
  return { ok: true, json: async () => ({ policy, capabilities: { available_engines: ['agy', 'droid'] } }) };
};
for (const file of ['dispatch_drawer.catalog.js', 'dispatch_drawer.js']) require(join(process.argv[1], file));
const drain = () => new Promise(resolve => setImmediate(resolve));
const nodes = root => [root, ...root.children.filter(k => k instanceof Element).flatMap(nodes)];
const click = (text, prefix = false) => {
  const match = nodes(body).find(k => k.tag === 'button' && (prefix ? k.textContent.startsWith(text) : k.textContent === text));
  assert.ok(match, `missing button: ${text}`);
  match.click();
};
const chips = () => nodes(body).filter(k => /^ds-chip(?: |$)/.test(k.className)).map(k => k.textContent);
const assertNative = () => {
  assert.deepEqual(chips(), ['AGY 内置', 'AGY Swarm', 'AGY ACP', 'Droid', 'Flash', '跟随主模型', 'Pro']);
  assert.doesNotMatch(body.textContent, /推理档位|回退到 Droid|flash[_ ]?lite|风险/i);
};
(async () => {
  trigger.click(); await drain();
  click('快搜侦察', true); assertNative();
  click('AGY ACP'); await drain();
  assert.deepEqual(posts.at(-1).roles.scout.primary, { channel: 'cli', engine: 'agy', model: 'hydrogen', effort: 'high' });
  assert.match(body.textContent, /推理档位/);
  assert.doesNotMatch(body.textContent, /回退到 Droid/);
  const acpModels = chips().slice(4);
  click('AGY Swarm'); await drain();
  assert.deepEqual(chips().slice(4), acpModels);
  assert.doesNotMatch(body.textContent, /回退到 Droid|Codex Fast|flash[_ ]?lite|风险|未装/i);
  assert.ok(!nodes(body).some(k => k.role === 'alert' && !k.hidden));
  click('Opus'); await drain();
  click('Max'); await drain();
  assert.equal(posts.at(-1).allow_swarm, true);
  assert.deepEqual(posts.at(-1).roles.scout.primary, { channel: 'swarm', engine: 'agy', model: 'opus', effort: 'max' });
  click('✕');
  const row = nodes(body).find(k => k.className === 'ds-row' && k.textContent.includes('AGY SwarmOpus · Max'));
  assert.ok(row && nodes(row).some(k => k['data-b'] === 'swarm'));
  row.click();
  click('AGY 内置'); await drain(); assertNative();
  assert.equal(posts.at(-1).allow_swarm, false);
  click('跟随主模型'); await drain();
  assert.deepEqual(posts.at(-1).roles.scout.primary, { channel: 'invoke_subagent', engine: 'agy', model: 'inherit', effort: '' });
  click('Droid'); await drain();
  assert.deepEqual(posts.at(-1).roles.scout.primary, { channel: 'cli', engine: 'droid', model: 'sol', effort: 'high' });
  assert.deepEqual(nodes(body).filter(k => k.className === 'ds-mod-sub').map(k => k.textContent), ['GPT', 'Gemini', 'Claude', 'Grok']);
  assert.doesNotMatch(body.textContent, /回退到 Droid|Codex Fast|flash[_ ]?lite|风险|未装/i);
  click('Astra'); await drain();
  click('极高'); await drain();
  assert.deepEqual(posts.at(-1).roles.scout.primary, { channel: 'cli', engine: 'droid', model: 'astra', effort: 'xhigh' });
  click('✕');
  const droidRow = nodes(body).find(k => k.className === 'ds-row' && k.textContent.includes('DroidAstra · 极高'));
  assert.ok(droidRow && nodes(droidRow).some(k => k['data-b'] === 'droid'));
  click('多方会审', true); click('+ 添加席位'); assertNative();
  assert.equal(nodes(body).filter(k => k.className === 'ds-chip is-on').at(-1).textContent, 'Flash');
  click('保存'); await drain();
  assert.deepEqual(posts.at(-1).roles.panel.seats.at(-1),
    { channel: 'invoke_subagent', engine: 'agy', model: 'flash', effort: '', enabled: true });
  click('AGY 内置Flash'); click('AGY Swarm'); await drain();
  assert.equal(posts.at(-1).allow_swarm, true);
  click('移除此席位'); await drain();
  assert.equal(posts.at(-1).allow_swarm, false);
  assert.deepEqual(posts.at(-1).fallbacks, posts[0].fallbacks);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script, str(assets), json.dumps(policy)], cwd=self.root,
            env=dict(os.environ, NODE_OPTIONS=""), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drawer_preserves_external_swarm_panel_hints_and_resolve_failure(self):
        assets = Path(__file__).resolve().parent
        policy = dict(dispatch_policy.default_policy(), allow_swarm=True)
        script = r"""
const assert = require('node:assert/strict');
const { join } = require('node:path');
let policy = JSON.parse(process.argv[2]);
let failResolve = false;
const posts = [];
class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}}); }
  setAttribute(key, value) { this[key] = value; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  addEventListener(key, listener) { this.handlers[key] = listener; }
  get textContent() { return this.children.map(k => k.textContent ?? k).join(''); }
  set textContent(value) { this.replaceChildren(value); }
  click() { this.handlers.click({ stopPropagation() {} }); }
  showModal() { this.open = true; }
  focus() {}
}
const trigger = new Element('button'), body = new Element('body');
global.document = { body, createElement: tag => new Element(tag), querySelector: () => null,
  getElementById: id => id === 'dispatchSettingsBtn' ? trigger : null };
global.location = { search: '', protocol: 'http:' };
global.window = { location };
global.setTimeout = () => 0;
global.fetch = async (url, opts) => {
  if (opts?.method === 'POST') {
    const payload = JSON.parse(opts.body);
    posts.push(payload);
    policy = { ...payload, revision: policy.revision + 1 };
    return { ok: true, json: async () => ({ policy }) };
  }
  if (failResolve) return { ok: false, status: 500, json: async () => ({ ok: false, error: 'boom' }) };
  return {
    ok: true,
    json: async () => ({
      policy,
      capabilities: { available_engines: ['agy'] },
      resolved: {
        scout: { channel: 'invoke_subagent', engine: 'agy', model: 'flash', effort: '', reason: 'fallback', skipped: [{ reason: 'candidate_disabled' }] },
        panel: { seats: [], skipped_seats: [{ order: 1, channel: 'cli', engine: 'codex', model: 'astra', reason: 'candidate_disabled' }] },
      },
    }),
  };
};
for (const file of ['dispatch_drawer.catalog.js', 'dispatch_drawer.js']) require(join(process.argv[1], file));
const drain = () => new Promise(resolve => setImmediate(resolve));
const nodes = root => [root, ...root.children.filter(k => k instanceof Element).flatMap(nodes)];
(async () => {
  trigger.click(); await drain();
  assert.match(body.textContent, /已禁用 → AGY 内置 Flash/);
  assert.match(body.textContent, /已跳过 Codex Astra 已禁用/);
  failResolve = true;
  const click = (text, prefix = false) => {
    const m = nodes(body).find(k => k.tag === 'button' && (prefix ? k.textContent.startsWith(text) : k.textContent === text));
    assert.ok(m, `missing button: ${text}`);
    m.click();
  };
  click('快搜侦察', true);
  click('AGY ACP');
  await drain();
  assert.equal(posts.at(-1).allow_swarm, true);
  click('✕');
  assert.doesNotMatch(body.textContent, /已禁用 →|已跳过 Codex Astra/);
  assert.ok(nodes(body).some(k => k.role === 'alert' && !k.hidden && /刷新失败/.test(k.textContent)));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script, str(assets), json.dumps(policy)], cwd=self.root,
            env=dict(os.environ, NODE_OPTIONS=""), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drawer_panel_seat_expert_editing_and_summary(self):
        assets = Path(__file__).resolve().parent
        policy = dispatch_policy.default_policy()
        script = r"""
const assert = require('node:assert/strict');
const { join } = require('node:path');
let policy = JSON.parse(process.argv[2]);
const posts = [];
class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}}); }
  setAttribute(key, value) { this[key] = value; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  addEventListener(key, listener) { this.handlers[key] = listener; }
  get textContent() { return this.children.map(k => k.textContent ?? k).join(''); }
  set textContent(value) { this.replaceChildren(value); }
  click() { this.handlers.click({ stopPropagation() {} }); }
  showModal() { this.open = true; }
  focus() {}
}
const trigger = new Element('button'), body = new Element('body');
global.document = { body, createElement: tag => new Element(tag), querySelector: () => null,
  getElementById: id => id === 'dispatchSettingsBtn' ? trigger : null };
global.location = { search: '', protocol: 'http:' };
global.window = { location };
global.setTimeout = () => 0;
global.fetch = async (url, opts) => {
  if (opts?.method === 'POST') {
    const payload = JSON.parse(opts.body);
    posts.push(payload);
    policy = { ...payload, revision: policy.revision + 1 };
  }
  return { ok: true, json: async () => ({ policy, capabilities: { available_engines: ['agy', 'codex'] } }) };
};
for (const file of ['dispatch_drawer.catalog.js', 'dispatch_drawer.js']) require(join(process.argv[1], file));
const drain = () => new Promise(resolve => setImmediate(resolve));
const nodes = root => [root, ...root.children.filter(k => k instanceof Element).flatMap(nodes)];
const click = (text, prefix = false) => {
  const m = nodes(body).find(k => k.tag === 'button' && (prefix ? k.textContent.startsWith(text) : k.textContent === text));
  assert.ok(m, `missing button: ${text}`);
  m.click();
};
const expertInput = () => nodes(body).find(k => k.tag === 'input' && k.type === 'text');
(async () => {
  trigger.click(); await drain();
  click('多方会审', true);
  assert.ok(nodes(body).some(k => k.className === 'ds-seat-main' && k.textContent === 'AGY 内置Pro'));
  click('+ 添加席位');
  let input = expertInput();
  assert.ok(input && input.maxlength === '40' && input.value === '');
  input.value = '  安全审计专家  ';
  input.handlers.input();
  assert.equal(expertInput(), input);
  click('AGY ACP'); click('Opus'); click('Max');
  assert.equal(expertInput().value, '安全审计专家');
  click('保存'); await drain();
  assert.deepEqual(posts.at(-1).roles.panel.seats.at(-1),
    { channel: 'cli', engine: 'agy', model: 'opus', effort: 'max', enabled: true, expert: '安全审计专家' });
  assert.deepEqual(Object.keys(posts.at(-1).roles.panel.seats[0]).sort(), ['channel', 'effort', 'enabled', 'engine', 'model']);
  const labeledRow = nodes(body).find(k => k.className === 'ds-seat-main' && k.textContent.includes('安全审计专家') && k.textContent.includes('Opus · Max'));
  assert.ok(labeledRow);
  labeledRow.click();
  input = expertInput();
  assert.equal(input.value, '安全审计专家');
  click('Codex'); await drain();
  assert.deepEqual(posts.at(-1).roles.panel.seats.at(-1),
    { channel: 'cli', engine: 'codex', model: 'sol', effort: 'max', enabled: true, expert: '安全审计专家' });
  input = expertInput();
  const longName = 'A'.repeat(45);
  input.value = longName;
  input.handlers.input();
  assert.equal(expertInput(), input);
  input.handlers.change(); await drain();
  assert.equal(posts.at(-1).roles.panel.seats.at(-1).expert, 'A'.repeat(40));
  assert.equal(input.value, 'A'.repeat(40));
  input.value = '   ';
  input.handlers.input();
  input.handlers.change(); await drain();
  assert.equal('expert' in posts.at(-1).roles.panel.seats.at(-1), false);
  assert.deepEqual(Object.keys(posts.at(-1).roles.panel.seats.at(-1)).sort(), ['channel', 'effort', 'enabled', 'engine', 'model']);
  click('✕');
  assert.ok(nodes(body).some(k => k.className === 'ds-seat-main' && k.textContent === 'CodexSol · Max'));
  click('CodexSol · Max');
  input = expertInput();
  input.value = '架构评审';
  input.handlers.input();
  click('✕'); await drain();
  assert.equal(posts.at(-1).roles.panel.seats.at(-1).expert, '架构评审');
  assert.ok(nodes(body).some(k => k.className === 'ds-seat-main' && k.textContent.includes('架构评审') && k.textContent.includes('Sol · Max')));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script, str(assets), json.dumps(policy)], cwd=self.root,
            env=dict(os.environ, NODE_OPTIONS=""), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
