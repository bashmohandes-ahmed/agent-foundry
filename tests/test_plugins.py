# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Day 8: browser/tool plugins behind the policy network gate.

Everything runs offline: transports and resolvers are fixtures, so
the suite proves the gate, SSRF guards, parsing and logging without
touching the network.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_foundry.agent import Agent
from agent_foundry.cli import main as cli_main
from agent_foundry.plugins import (
    BrowserPlugin, Plugin, PluginError, PluginRegistry,
    default_registry, fixture_registry, html_to_text,
    parse_search_results, redact_secrets, static_url_problem,
    validate_url)
from agent_foundry.policy import Decision, Policy, Risk
from agent_foundry.providers import MockProvider
from agent_foundry.roles import DEFAULT_ROLES, NETWORK_TOOLS, Team
from agent_foundry.routing import RESEARCH_TOOLS, classify_proposal

PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731


def browser(pages, resolver=PUBLIC, **kwargs):
    """BrowserPlugin over a {url: (status, headers, body)} map."""
    def transport(url, timeout, max_bytes):
        for prefix, response in pages.items():
            if url.startswith(prefix):
                status, headers, body = response
                if isinstance(body, str):
                    body = body.encode()
                return status, headers, body
        return 404, {"content-type": "text/html"}, b"not found"
    return BrowserPlugin(transport=transport, resolver=resolver,
                         **kwargs)


HTML = {"content-type": "text/html; charset=utf-8"}


class TestUrlSafety(unittest.TestCase):
    def test_public_https_ok(self):
        self.assertIsNone(
            static_url_problem("https://docs.python.org/3/library/"))
        self.assertEqual(
            validate_url("https://docs.example.com/x", PUBLIC),
            "https://docs.example.com/x")

    def test_scheme_and_credentials_refused(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x",
                    "javascript:alert(1)", "example.com/no-scheme",
                    "https://user:pass@docs.example.com/"):
            self.assertIsNotNone(static_url_problem(url), url)

    def test_local_and_private_literal_refused(self):
        for url in ("http://localhost/admin",
                    "http://127.0.0.1/admin",
                    "http://10.0.0.5/", "http://192.168.1.1/",
                    "http://[::1]/", "http://169.254.169.254/latest/",
                    "https://service.internal/", "https://x.local/"):
            self.assertIsNotNone(static_url_problem(url), url)

    def test_nonstandard_port_refused(self):
        self.assertIn("port", static_url_problem(
            "https://docs.example.com:8443/"))
        self.assertIsNone(static_url_problem(
            "https://docs.example.com:443/"))

    def test_credential_query_param_refused_without_echo(self):
        problem = static_url_problem(
            "https://docs.example.com/?api_key=hunter2secret")
        self.assertIn("api_key", problem)
        self.assertNotIn("hunter2secret", problem)

    def test_dns_to_private_refused(self):
        with self.assertRaises(PluginError) as ctx:
            validate_url("https://evil.example.com/",
                         lambda host: ["93.184.216.34", "10.1.2.3"])
        self.assertIn("non-public", str(ctx.exception))

    def test_dns_failure_is_clean_error(self):
        def boom(host):
            raise OSError("no such host")
        with self.assertRaises(PluginError):
            validate_url("https://nope.example.com/", boom)


class TestFetch(unittest.TestCase):
    def test_html_extraction_title_links_untrusted(self):
        plugin = browser({"https://docs.example.com/retry": (
            200, HTML,
            "<html><head><title>Retry</title>"
            "<script>steal()</script></head><body>"
            "<h1>Retry policy</h1><p>Doubles each time.</p>"
            '<a href="/changelog">Changelog</a>'
            '<a href="http://127.0.0.1/admin">bad</a>'
            "</body></html>")})
        out = plugin.fetch_url(
            {"url": "https://docs.example.com/retry"})
        self.assertEqual(out["title"], "Retry")
        self.assertIn("Doubles each time.", out["text"])
        self.assertNotIn("steal", out["text"])
        self.assertTrue(out["untrusted_content"])
        urls = [link["url"] for link in out["links"]]
        self.assertIn("https://docs.example.com/changelog", urls)
        self.assertNotIn("http://127.0.0.1/admin", urls)

    def test_redirect_followed_and_revalidated(self):
        plugin = browser({
            "https://docs.example.com/old": (
                301, {"location": "/new"}, b""),
            "https://docs.example.com/new": (200, HTML, "<p>hi</p>"),
        })
        out = plugin.fetch_url({"url": "https://docs.example.com/old"})
        self.assertEqual(out["redirects"], 1)
        self.assertTrue(out["url"].endswith("/new"))

    def test_redirect_to_private_refused(self):
        plugin = browser({"https://docs.example.com/old": (
            302, {"location": "http://169.254.169.254/latest/"}, b"")})
        with self.assertRaises(PluginError):
            plugin.fetch_url({"url": "https://docs.example.com/old"})

    def test_redirect_loop_capped(self):
        plugin = browser({"https://docs.example.com/loop": (
            302, {"location": "/loop"}, b"")})
        with self.assertRaises(PluginError) as ctx:
            plugin.fetch_url({"url": "https://docs.example.com/loop"})
        self.assertIn("redirect", str(ctx.exception))

    def test_http_error_and_content_type_and_size(self):
        plugin = browser({
            "https://docs.example.com/missing": (404, HTML, "no"),
            "https://docs.example.com/bin": (
                200, {"content-type": "application/octet-stream"},
                b"\x00\x01"),
            "https://docs.example.com/big": (
                200, {"content-type": "text/plain"}, "x" * 600_000),
        })
        for url in ("missing", "bin", "big"):
            with self.assertRaises(PluginError, msg=url):
                plugin.fetch_url(
                    {"url": f"https://docs.example.com/{url}"})

    def test_text_truncation_and_json(self):
        plugin = browser({
            "https://docs.example.com/long": (
                200, {"content-type": "text/plain"}, "word " * 500),
            "https://docs.example.com/data": (
                200, {"content-type": "application/json"},
                '{"a": 1}'),
        })
        out = plugin.fetch_url(
            {"url": "https://docs.example.com/long",
             "max_chars": 200})
        self.assertTrue(out["truncated"])
        self.assertEqual(len(out["text"]), 200)
        out = plugin.fetch_url({"url": "https://docs.example.com/data"})
        self.assertIn('"a": 1', out["text"])

    def test_secret_in_page_redacted(self):
        plugin = browser({"https://docs.example.com/leak": (
            200, {"content-type": "text/plain"},
            "config api_key = 'supersecretvalue123' end")})
        out = plugin.fetch_url(
            {"url": "https://docs.example.com/leak"})
        self.assertNotIn("supersecretvalue123", out["text"])
        self.assertEqual(out["redactions"], 1)

    def test_bad_caps_refused(self):
        plugin = browser({})
        for args in ({"url": "https://x.example.com/",
                      "max_chars": 10},
                     {"url": "https://x.example.com/",
                      "timeout": 999}):
            with self.assertRaises(PluginError):
                plugin.fetch_url(args)


class TestSearch(unittest.TestCase):
    def test_fixture_search_unwraps_and_labels(self):
        registry = fixture_registry()
        out = registry.call("web_search",
                            {"query": "retry policy", "limit": 5})
        self.assertEqual(out["result_count"], 2)
        self.assertEqual(out["results"][0]["url"],
                         "https://docs.example.com/retry")
        self.assertTrue(out["untrusted_content"])

    def test_parse_drops_private_results(self):
        markup = (
            '<a class="result__a" href="http://127.0.0.1/admin">x</a>'
            '<a class="result__snippet" href="#">s</a>'
            '<a class="result__a" href="https://ok.example.com/">y</a>'
            '<a class="result__snippet" href="#">t</a>')
        results = parse_search_results(markup, "https://search/")
        self.assertEqual([r["url"] for r in results],
                         ["https://ok.example.com/"])

    def test_secret_query_refused_without_echo(self):
        plugin = browser({})
        with self.assertRaises(PluginError) as ctx:
            plugin.web_search(
                {"query": "api_key = 'supersecretvalue123'"})
        self.assertNotIn("supersecretvalue123", str(ctx.exception))


class TestRegistry(unittest.TestCase):
    def test_register_call_describe(self):
        registry = default_registry()
        self.assertEqual(registry.tools(),
                         ("fetch_url", "web_search"))
        self.assertEqual(registry.owner("fetch_url"), "browser")
        self.assertEqual(registry.describe()[0]["name"], "browser")
        with self.assertRaises(PluginError):
            registry.call("nope", {})

    def test_duplicate_plugin_or_tool_refused(self):
        registry = default_registry()
        with self.assertRaises(PluginError):
            registry.register(Plugin(
                "browser", "again", ("other",), lambda t, a: {}))
        with self.assertRaises(PluginError):
            registry.register(Plugin(
                "other", "clash", ("fetch_url",), lambda t, a: {}))

    def test_custom_plugin_tool(self):
        registry = PluginRegistry()
        registry.register(Plugin(
            "echo", "echoes", ("echo",),
            lambda tool, args: {"echo": args.get("text", "")}))
        self.assertEqual(registry.call("echo", {"text": "hi"}),
                         {"echo": "hi"})


class TestNetworkGate(unittest.TestCase):
    def classify(self, policy, tool="fetch_url",
                 args=None):
        return policy.classify(
            tool, args or {"url": "https://docs.example.com/"})

    def test_default_ask_even_in_auto(self):
        verdict = self.classify(Policy(mode="auto"))
        self.assertEqual(verdict.decision, Decision.ASK)
        self.assertEqual(verdict.risk, Risk.NETWORK)

    def test_off_denies_allow_allows(self):
        self.assertEqual(
            self.classify(Policy(mode="auto", network="off")).decision,
            Decision.DENY)
        self.assertEqual(
            self.classify(
                Policy(mode="auto", network="allow")).decision,
            Decision.ALLOW)

    def test_approver_decides_ask(self):
        yes = Policy(mode="auto", approver=lambda w, r, m: True)
        no = Policy(mode="auto", approver=lambda w, r, m: False)
        self.assertEqual(self.classify(yes).decision, Decision.ALLOW)
        self.assertEqual(self.classify(no).decision, Decision.DENY)

    def test_observe_may_research_through_gate(self):
        verdict = self.classify(Policy(mode="observe",
                                       network="allow"))
        self.assertEqual(verdict.decision, Decision.ALLOW)
        # ...but observe still cannot write.
        self.assertEqual(
            Policy(mode="observe", network="allow").classify(
                "write_file", {"path": "a.py"}).decision,
            Decision.DENY)

    def test_bad_args_denied_before_gate(self):
        policy = Policy(mode="auto", network="allow")
        for tool, args in (
                ("fetch_url", {"url": "http://127.0.0.1/"}),
                ("fetch_url", {"url": "https://x.example.com/",
                               "max_chars": 5}),
                ("web_search", {"query": ""}),
                ("web_search", {"query": "x", "limit": 99}),
                ("web_search",
                 {"query": "api_key = 'supersecretvalue123'"})):
            verdict = policy.classify(tool, args)
            self.assertEqual(verdict.decision, Decision.DENY,
                             (tool, args))
            self.assertNotIn("supersecretvalue123", verdict.reason)

    def test_network_shell_command_follows_gate(self):
        cmd = {"command": "curl https://example.com"}
        self.assertEqual(
            Policy(mode="auto").classify("run_command", cmd).decision,
            Decision.ASK)
        self.assertEqual(
            Policy(mode="auto", network="off").classify(
                "run_command", cmd).decision, Decision.DENY)
        self.assertEqual(
            Policy(mode="auto", network="allow").classify(
                "run_command", cmd).decision, Decision.ALLOW)

    def test_unknown_network_setting_refused(self):
        with self.assertRaises(ValueError):
            Policy(network="sometimes")


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="foundry-plugins-"))
        (self.root / "app.py").write_text("x = 1\n")

    def run_agent(self, script, policy, plugins=None):
        agent = Agent(self.root, MockProvider(script), policy=policy,
                      memory=False,
                      plugins=plugins if plugins is not None
                      else fixture_registry())
        return agent, agent.run("research task")


class TestAgentIntegration(AgentCase):
    SCRIPT = [
        {"tool": "web_search", "args": {"query": "retry policy"}},
        {"tool": "fetch_url",
         "args": {"url": "https://docs.example.com/retry"}},
        {"tool": "finish", "args": {"summary": "researched"}},
    ]

    def test_allowed_calls_logged_with_verdicts(self):
        agent, result = self.run_agent(
            list(self.SCRIPT), Policy(mode="auto", network="allow"))
        self.assertEqual(result.status, "done")
        kinds = [ev.kind for ev in agent.log.read()]
        self.assertEqual(kinds.count("plugin_call"), 2)
        verdicts = [ev.payload for ev in agent.log.read()
                    if ev.kind == "policy_verdict"]
        self.assertTrue(all(v["risk"] == "network"
                            and v["decision"] == "allow"
                            for v in verdicts))
        calls = result.evidence["plugins"]["calls"]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c["ok"] for c in calls))
        self.assertEqual(result.evidence["plugins"]["network"],
                         "allow")
        ok, _msg = agent.log.verify()
        self.assertTrue(ok)

    def test_denied_call_logged_and_never_executed(self):
        agent, result = self.run_agent(
            list(self.SCRIPT), Policy(mode="auto", network="off"))
        kinds = [ev.kind for ev in agent.log.read()]
        self.assertIn("plugin_denied", kinds)
        self.assertNotIn("plugin_call", kinds)
        calls = result.evidence["plugins"]["calls"]
        self.assertTrue(all(not c["ok"] for c in calls))

    def test_plugins_disabled_removes_tools(self):
        agent, result = self.run_agent(
            list(self.SCRIPT), Policy(mode="auto", network="allow"),
            plugins=False)
        self.assertFalse(result.evidence["plugins"]["enabled"])
        verdicts = [ev.payload for ev in agent.log.read()
                    if ev.kind == "policy_verdict"]
        self.assertTrue(all(v["decision"] == "deny"
                            for v in verdicts))

    def test_plugin_failure_is_observation_not_crash(self):
        script = [
            {"tool": "fetch_url",
             "args": {"url": "https://docs.example.com/nope"}},
            {"tool": "finish", "args": {"summary": "gave up"}},
        ]
        agent, result = self.run_agent(
            script, Policy(mode="auto", network="allow"))
        self.assertEqual(result.status, "done")
        call = result.evidence["plugins"]["calls"][0]
        self.assertFalse(call["ok"])
        self.assertIn("404", call["error"])

    def test_roles_and_routing_include_network_tools(self):
        for spec in DEFAULT_ROLES.values():
            for tool in NETWORK_TOOLS:
                self.assertIn(tool, spec.tools, spec.name)
        for tool in NETWORK_TOOLS:
            self.assertIn(tool, RESEARCH_TOOLS)
            self.assertEqual(classify_proposal(tool), "research")

    def test_team_planner_researches_through_gate(self):
        providers = {
            "planner": MockProvider([
                {"tool": "web_search",
                 "args": {"query": "retry policy"}},
                {"tool": "finish", "args": {"summary": json.dumps({
                    "steps": ["leave app.py"], "files": ["app.py"],
                    "acceptance": ["x stays 1"], "risks": []})}}]),
            "coder": MockProvider([
                {"tool": "patch_file",
                 "args": {"path": "app.py", "old": "x = 1",
                          "new": "x = 2"}},
                {"tool": "run_command",
                 "args": {"command":
                          "python3 -m py_compile app.py"}},
                {"tool": "finish", "args": {"summary": "done"}}]),
            "reviewer": MockProvider([
                {"tool": "submit_review",
                 "args": {"verdict": "approve", "summary": "ok",
                          "findings": []}}]),
        }
        team = Team(self.root, providers,
                    operator_policy=Policy(mode="auto",
                                           network="allow"),
                    verify_command="python3 -m py_compile app.py",
                    memory=False, plugins=fixture_registry())
        result = team.run("bump x")
        self.assertEqual(result.status, "done", result.summary)
        calls = result.evidence["plugins"]["calls"]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["ok"])


class TestCli(unittest.TestCase):
    def test_plugins_demo_and_list(self):
        self.assertEqual(cli_main(["plugins", "demo"]), 0)
        self.assertEqual(cli_main(["plugins", "list"]), 0)

    def test_cli_fetch_private_denied(self):
        self.assertEqual(
            cli_main(["plugins", "fetch", "http://127.0.0.1/admin",
                      "--yes"]), 2)

    def test_cli_search_network_off_denied(self):
        self.assertEqual(
            cli_main(["plugins", "search", "retry", "--network",
                      "off", "--yes"]), 2)

    def test_redact_and_extract_helpers(self):
        text, count = redact_secrets("token ghp_" + "a" * 24)
        self.assertEqual(count, 1)
        self.assertNotIn("ghp_", text)
        out = html_to_text(
            "<title>T</title><p>Hello <b>world</b></p>",
            "https://docs.example.com/")
        self.assertEqual(out["title"], "T")
        self.assertIn("Hello world", out["text"])


if __name__ == "__main__":
    unittest.main()
