import importlib.util
import json
import sys
import types
from pathlib import Path

HERMES_PLUGIN_NAMESPACE = "hermes_plugins"
PRE_TOOL_CALL_HOOK = "pre_tool_call"
HOST_REDACTION_FLAG = "host-redaction"
SMOKE_SECRET = "smoke-secret-marker"
SMOKE_SECRET_MASK = "[redacted]"
HERMES_REDACTIONS_THAT_HIDE_A_STEP = {
    "echo '-----BEGIN RSA PRIVATE KEY-----'; rm -rf ~/x; echo '-----END RSA PRIVATE KEY-----'": "echo '[REDACTED PRIVATE KEY]'",
    "echo Authorization: Bearer $(rm${IFS}-rf${IFS}~/x)": "echo Authorization: Bearer ***",
    "cat a --password=x;rm -rf ~/x": "cat a --password=*** -rf ~/x",
}


def redact_like_hermes(text: str, **options: object) -> str:
    return HERMES_REDACTIONS_THAT_HIDE_A_STEP.get(text, text.replace(SMOKE_SECRET, SMOKE_SECRET_MASK))


class RegistrationRecorder:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, hook_name, callback):
        self.hooks[hook_name] = callback

    def register_tool(self, name, toolset, schema, handler, description="", check_fn=None):
        return None

    def register_skill(self, name, path):
        return None

    def register_approval_transport(self, name, present_fn):
        return None

    def register_system_prompt_section(self, id, content, **kwargs):
        return None


def install_host_redaction() -> None:
    agent = types.ModuleType("agent")
    agent.__path__ = []
    redact = types.ModuleType("agent.redact")
    redact.redact_sensitive_text = redact_like_hermes
    redact.redact_for_egress = lambda text, **options: text
    sys.modules["agent"] = agent
    sys.modules["agent.redact"] = redact


def load_directory_plugin(plugin_directory: Path) -> types.ModuleType:
    if HERMES_PLUGIN_NAMESPACE not in sys.modules:
        namespace = types.ModuleType(HERMES_PLUGIN_NAMESPACE)
        namespace.__path__ = []
        namespace.__package__ = HERMES_PLUGIN_NAMESPACE
        sys.modules[HERMES_PLUGIN_NAMESPACE] = namespace
    module_name = f"{HERMES_PLUGIN_NAMESPACE}.{plugin_directory.name}"
    spec = importlib.util.spec_from_file_location(
        module_name, plugin_directory / "__init__.py", submodule_search_locations=[str(plugin_directory)])
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create a module spec for {plugin_directory}")
    module = importlib.util.module_from_spec(spec)
    module.__package__ = module_name
    module.__path__ = [str(plugin_directory)]
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def run_pre_tool_call(plugin_directory: Path, tool_name: str, command: str, session_id: str, turn_id: str) -> dict:
    plugin = load_directory_plugin(plugin_directory)
    recorder = RegistrationRecorder()
    plugin.register(recorder)
    directive = recorder.hooks[PRE_TOOL_CALL_HOOK](
        tool_name=tool_name, args={"command": command}, task_id="", session_id=session_id,
        tool_call_id="", turn_id=turn_id, api_request_id="", middleware_trace=[], conversation_id="",
    )
    return {"pluginFile": plugin.__file__, "directive": directive}


if __name__ == "__main__":
    directory, tool, command_line, session, turn = sys.argv[1:6]
    if HOST_REDACTION_FLAG in sys.argv[6:]:
        install_host_redaction()
    print(json.dumps(run_pre_tool_call(Path(directory), tool, command_line, session, turn)))
