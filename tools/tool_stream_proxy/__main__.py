"""CLI entrypoint for ThinkTank local transparent tool-stream proxy."""
from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

from .server import ProxyConfig, ToolStreamProxyServer


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m tool_stream_proxy",
        description="Local transparent OpenAI-compatible text-tool streaming proxy for buffered models.",
    )
    ap.add_argument("--upstream", required=True, help="Upstream OpenAI-compatible base URL (e.g. https://gateway/v1)")
    ap.add_argument("--host", default="127.0.0.1", help="Listen host (default: 127.0.0.1; loopback recommended)")
    ap.add_argument("--port", type=int, default=18080, help="Listen port (default: 18080)")
    ap.add_argument("--provider", default=None, help="Optional Provider ID for provider/model profile matching")
    ap.add_argument("--policy", type=Path, default=None, help="Path to Runtime V2 policy.json (default: repo policy.json)")
    ap.add_argument(
        "--force-model",
        action="append",
        default=[],
        help="Force text-tool translation for an additional model ID (repeatable)",
    )
    ap.add_argument("--timeout", type=float, default=300.0, help="Upstream HTTP socket timeout in seconds")
    ap.add_argument("--keepalive", type=float, default=2.0, help="SSE keepalive interval while buffering long tool bodies")
    ap.add_argument("--insecure", action="store_true", help="Disable TLS verification for internal self-signed certs")
    ap.add_argument("--verbose", action="store_true", help="Log request summaries (never logs API keys or file content)")
    args = ap.parse_args(argv)

    extra_profiles = {
        m: {
            "execution_mode": "hybrid",
            "tool_argument_streaming": "buffered",
            "long_content_transport": "text_stream",
        }
        for m in args.force_model
    }
    cfg = ProxyConfig(
        upstream_base_url=args.upstream,
        listen_host=args.host,
        listen_port=args.port,
        provider_id=args.provider,
        policy_path=args.policy,
        extra_profiles=extra_profiles,
        upstream_timeout_s=args.timeout,
        keepalive_interval_s=args.keepalive,
        insecure_tls=args.insecure,
        verbose=args.verbose,
    )
    server = ToolStreamProxyServer(cfg)

    def _stop(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    actual_port = server.server_address[1]
    sys.stderr.write(
        json.dumps(
            {
                "event": "tool_stream_proxy_ready",
                "listen": f"http://{cfg.listen_host}:{actual_port}/v1",
                "upstream_host": server.upstream_parsed.hostname,
                "profiles": sorted(server.profiles.keys()),
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
