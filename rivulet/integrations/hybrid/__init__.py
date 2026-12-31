"""Shared CUA Core (Rivulet 1.5.3).

Qt-free, DSH-free and experiment-free implementation shared by the native
client and the DSH plugin. Hosts only adapt their UI, model loop and platform
provider to ``SharedCuaService``.
"""
from rivulet.integrations.hybrid.authorization import (
    CORE_VERSION, HostAuthorization, controlled_state_dir, atomic_json_transaction,
)
from rivulet.integrations.hybrid.browser import BrowserAdapter, BrowserTaskRunnerBackend
from rivulet.integrations.hybrid.contracts import (
    Action, CAPABILITIES, CoreError, GroundedTarget, HostScope,
    Observation, ObservationMetrics, ObservationRequest, PendingReceipt,
    REASON_CODES, Receipt, TimingAccumulator, UnifiedReceipt,
)
from rivulet.integrations.hybrid.observation import ObservationService
from rivulet.integrations.hybrid.recovery import RecoveryController, TrustedVerifierRegistry
from rivulet.integrations.hybrid.router import CapabilityRouter, HybridRouter, select_capability
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.integrations.hybrid.skills import SkillExecutor, SkillRegistry
from rivulet.integrations.hybrid.teach import (
    DemonstrationInterpreter, HostAgentInterpreter, ModelProviderInterpreter, TeachService,
)

__all__ = [
    "CORE_VERSION", "SharedCuaService", "HostScope", "ObservationRequest",
    "GroundedTarget", "UnifiedReceipt", "ObservationMetrics", "PendingReceipt",
    "CoreError", "CAPABILITIES", "REASON_CODES",
    "Observation", "Action", "Receipt", "TimingAccumulator",
    "HybridRouter", "CapabilityRouter", "select_capability",
    "HostAuthorization", "controlled_state_dir", "atomic_json_transaction",
    "ObservationService", "RecoveryController", "TrustedVerifierRegistry",
    "BrowserAdapter", "BrowserTaskRunnerBackend",
    "TeachService", "DemonstrationInterpreter", "ModelProviderInterpreter",
    "HostAgentInterpreter", "SkillRegistry", "SkillExecutor",
]
