"""A Google-only quickstart must make both inference calls with the key from .env."""

import json
import os
import re
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from shlex import join
from tempfile import TemporaryDirectory
from threading import Thread

import yaml


def check_compose_command(block, sandbox, env, keys):
    # Observe only arguments and inherited names at the Docker boundary, not interpolation.
    docker = sandbox / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\"\n"
        f"for key in {join(keys)}; do\n"
        "  if printenv \"$key\" >/dev/null; then printf 'inherited %s\\n' \"$key\"; fi\n"
        "done\n"
    )
    docker.chmod(0o700)
    overrides = dict.fromkeys(keys, "fixture-override")
    start_env = {
        **env,
        **overrides,
        "PATH": f"{sandbox}:{env['PATH']}",
        "COMPOSE_ENV_FILES": "other.env",
        "COMPOSE_DISABLE_ENV_FILE": "1",
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", block],
        cwd=sandbox, env=start_env, capture_output=True, timeout=10, text=True,
    )
    assert result.returncode == 0, result.stderr
    commands = result.stdout.splitlines()
    assert "compose --env-file .env up -d" in commands, "startup must explicitly select the edited .env"
    assert not any(line.startswith("inherited ") for line in commands), commands
    assert commands == [
        "compose --env-file .env up -d",
        "compose --env-file .env logs --tail=20 litellm",
    ], commands


def main():
    quickstart = Path(__file__).resolve().parents[1] / "quickstart"
    compose = yaml.safe_load((quickstart / "compose.yaml").read_text())["services"]["litellm"]
    config = yaml.safe_load((quickstart / "litellm.config.yaml").read_text())
    port = int(compose["ports"][0].split(":")[1])
    requests = []
    fake_key = "sk-" + "0a" * 16

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"fixture":"ready"}\n')

    readme = (quickstart / "README.md").read_text()
    blocks = re.findall(r"```bash\n(.*?)```", readme, re.S)
    start = next(block for block in blocks if "docker compose" in block)
    examples = next(block for block in blocks if "/v1/messages" in block)
    assert "/v1/chat/completions" in examples, "the OpenAI example must make an inference call"
    assert f":{port}/v1/" in examples, "examples must target the Compose port"

    with TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            script = examples.replace(f":{port}/v1/", f":{server.server_port}/v1/")
            # Catch credential regressions before handing off to the real curl.
            guard = f'''curl() {{
                [[ "$*" != *{fake_key}* ]] || return 91
                [[ $(env) != *{fake_key}* ]] || return 92
                command curl "$@"
            }}
            '''
            shell = ["bash", "--noprofile", "--norc", "-xc"]
            env = {"PATH": os.defpath, "HOME": tmp}
            sandbox = Path(tmp) / "quickstart"
            sandbox.mkdir()
            dotenv = sandbox / ".env"
            setup = shell + [blocks[0]]
            created = subprocess.run(setup, cwd=tmp, env=env, capture_output=True, timeout=10)
            assert created.returncode == 0, created.stderr.decode()
            original = dotenv.read_text()
            match = re.fullmatch(r"LITELLM_MASTER_KEY=(sk-[0-9a-f]{32})\nGEMINI_API_KEY=\n", original)
            assert match and dotenv.stat().st_mode & 0o777 == 0o600
            assert match[1].encode() not in created.stdout + created.stderr
            keys = [entry.split("=", 1)[0] for entry in compose["environment"]]
            check_compose_command(start, sandbox, env, keys)
            refused = subprocess.run(setup, cwd=tmp, env=env, capture_output=True, timeout=10)
            assert refused.returncode != 0 and dotenv.read_text() == original
            dotenv.unlink()
            for target in (Path(os.devnull), Path("missing.env")):
                dotenv.symlink_to(target)
                refused = subprocess.run(setup, cwd=tmp, env=env, capture_output=True, timeout=10)
                assert refused.returncode != 0, f"setup accepted a .env symlink to {target}"
                assert dotenv.readlink() == target and not (sandbox / "missing.env").exists()
                dotenv.unlink()

            inference = shell + [guard + script]
            provider = "GEMINI_API_KEY=fixture-google-key"
            dotenv.write_text(f"{provider}\n")
            failed = subprocess.run(inference, cwd=sandbox, env=env, capture_output=True, timeout=10)
            assert failed.returncode != 0 and not requests, "missing master key must stop both requests"
            dotenv.write_bytes(f"LITELLM_MASTER_KEY={fake_key}\r\r\n{provider}\r\n".encode())
            failed = subprocess.run(inference, cwd=sandbox, env=env, capture_output=True, timeout=10)
            assert failed.returncode != 0 and not requests, "a second trailing CR must be rejected"
            for newline in ("\n", "\r\n"):
                dotenv.write_bytes(f"LITELLM_MASTER_KEY={fake_key}{newline}{provider}{newline}".encode())
                result = subprocess.run(inference, cwd=sandbox, env=env, capture_output=True, timeout=10)
                assert fake_key.encode() not in result.stdout + result.stderr, "master key leaked to output"
                assert result.returncode == 0, f".env with {newline!r} failed: {result.stderr.decode()}"
        finally:
            server.shutdown()
            thread.join()

    assert [path for path, _, _ in requests] == ["/v1/chat/completions", "/v1/messages"] * 2
    for (_, openai, _), (_, anthropic, _) in zip(requests[::2], requests[1::2]):
        assert openai["Authorization"] == f"Bearer {fake_key}"
        assert anthropic["x-api-key"] == fake_key and anthropic["anthropic-version"] == "2023-06-01"
    routes = {entry["model_name"]: entry["litellm_params"] for entry in config["model_list"]}
    assert len({body["model"] for _, _, body in requests}) == 1
    for _, headers, body in requests:
        route = routes[body["model"]]
        assert route["model"].startswith("gemini/") and route["api_key"] == "os.environ/GEMINI_API_KEY"
        assert headers["Content-Type"] == "application/json"
        assert body["max_tokens"] > 0 and body["messages"][0]["content"]
    assert "GEMINI_API_KEY=${GEMINI_API_KEY:-}" in compose["environment"]
    assert "LITELLM_MASTER_KEY=${LITELLM_MASTER_KEY}" in compose["environment"]
    assert config["general_settings"]["master_key"] == "os.environ/LITELLM_MASTER_KEY"
    print("OK: .env setup, Compose command arguments, and both inference requests with LF and CRLF")


if __name__ == "__main__":
    main()
