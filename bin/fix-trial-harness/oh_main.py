# Launcher: the OpenHands CLI has no turn-limit flag, so cap Conversation iterations via MAX_TURNS.
import os, sys
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
_o = LocalConversation.__init__
def _i(self, *a, **k):
    k.setdefault("max_iteration_per_run", int(os.environ.get("MAX_TURNS", "40")))
    _o(self, *a, **k)
LocalConversation.__init__ = _i
# no outbound: (1) PyPI update check in the splash, (2) clone of the public skills repo from github
import openhands_cli.version_check as vc
vc.check_for_updates = lambda timeout=2.0: vc.VersionInfo(vc.__version__, None, False, None)
import openhands_cli.stores.agent_store as ast
_AC = ast.AgentContext
ast.AgentContext = lambda **kw: _AC(**{**kw, "load_public_skills": False})
from openhands_cli.entrypoint import main
sys.argv[0] = "openhands"; main()
