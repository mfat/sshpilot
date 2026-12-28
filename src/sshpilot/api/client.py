"""Typed frontend-independent sshPilot client contract."""

from typing import Any, Dict, List, Optional, Protocol, Tuple, Union

from .capabilities import Capabilities
from .events import CoreEventCallback, Subscription
from .terminal_events import (
    TerminalContinuityCallback,
    TerminalEofCallback,
    TerminalErrorCallback,
    TerminalOutputCallback,
    TerminalSubscription,
)
from .models.connections import (
    AsbruImportPreview,
    AsbruImportRequest,
    AsbruImportResult,
    ConnectionDetails,
    ConnectionEditorDetails,
    ConfigConflict,
    ConfigSyntaxError,
    EarlierDirective,
    ConnectionEditEvaluation,
    EvaluateConnectionEditRequest,
    EvaluateSshConfigDraftRequest,
    SshConfigDraftEvaluation,
    EffectiveConfigComparison,
    UnsavedHostCheckRequest,
    UnsavedHostCheckResult,
    ConnectionMutationResult,
    ConnectionSummary,
    CreateConnectionRequest,
    DeleteConnectionPasswordRequest,
    DeleteConnectionRequest,
    DeleteConnectionResult,
    DeleteConnectionsRequest,
    DeleteConnectionsResult,
    StoreConnectionPasswordRequest,
    SetSessionConnectionPasswordRequest,
    DeleteKeyPassphraseRequest,
    SaveSshConfigTextRequest,
    SplitConnectionRequest,
    SshConfigText,
    StoreKeyPassphraseRequest,
    UpdateConnectionRequest,
)
from .models.connection_store import (
    AddTagToConnectionsRequest,
    ConnectionStoreSnapshot,
    SetGroupColorRequest,
    PlaceGroupRequest,
    CopyConnectionToGroupRequest,
    MoveConnectionsRequest,
    SetConnectionLayoutRequest,
    RemoveConnectionFromGroupRequest,
    ReorderConnectionRequest,
    RenameTagRequest,
)
from .models.identity import (
    AgentKeyList,
    AgentKeyMutationRequest,
    AuthorizedKeyList,
    DeployKeyRequest,
    FetchPublicKeysRequest,
    IdentityProviderRegistry,
    IdentityState,
    ImportedPublicKeyList,
    ListAuthorizedKeysRequest,
    ListProviderAgentKeysRequest,
    PinAgentKeyRequest,
    PinnedAgentKey,
    RemoveAuthorizedKeyRequest,
    UpdateIdentityConfigurationRequest,
    UpdateIdentitySelectionRequest,
)
from .models.pre_command import PreCommandTestResult
from .models.interactions import (
    InteractionClaim,
    InteractionDecisionRequest,
    InteractionId,
    InteractionSummary,
)
from .models.keys import (
    DeleteKeyRequest,
    DeleteKeyResult,
    GenerateKeyRequest,
    GenerateKeyResult,
    KeyList,
    ListKeysRequest,
    PublicKeyResult,
    ReadPublicKeyRequest,
    VerifyKeyPassphraseRequest,
    VerifyKeyPassphraseResult,
)
from .models.secrets import (
    BitwardenStatus,
    RbwStatus,
    SecretBackendRegistry,
    SecretBackendState,
    SecretConfiguration,
    SecretOperationResult,
    SecretTransferPreview,
    SecretTransferResult,
    SecretUnlockResult,
    UpdateSecretConfigurationRequest,
)
from .models.known_hosts import (
    KnownHostsMutationResult,
    KnownHostsSnapshot,
    RemoveKnownHostEntriesRequest,
)
from .models.sessions import (
    AttachSessionRequest,
    AttachSessionResult,
    CloseSessionRequest,
    DetachSessionRequest,
    OpenSessionRequest,
    SessionSummary,
)
from .models.terminal import (
    BroadcastTerminalInputRequest,
    ClaimTerminalInputRequest,
    ExternalTerminalLaunchSpec,
    ReleaseTerminalInputRequest,
    ReplayRequest,
    ReplayResult,
    ResizeTerminalRequest,
    TerminalInputStatus,
    TerminalInputStatusRequest,
    TerminalInput,
    TerminalOutputAck,
)
from .models.common import (
    ConnectionId,
    ForwardId,
    SessionId,
    SftpServiceId,
    TransferId,
)
from .models.operations import (
    AttachSftpRequest,
    ClaimForwardRequest,
    CloseForwardRequest,
    CloseSftpRequest,
    CheckTerminalForwardsRequest,
    ForwardSummary,
    SharedLogin,
    TerminalForward,
    ListDirectoryRequest,
    ListDirectoryResult,
    OpenForwardRequest,
    OpenSftpRequest,
    OperationId,
    OperationSummary,
    RemoteFileEntry,
    SftpChmodRequest,
    SftpCopyRequest,
    SftpDirectorySizeRequest,
    SftpFilesystemUsage,
    SftpIdNames,
    SftpPathRequest,
    SftpRemoveResult,
    SftpReadFileRequest,
    SftpReadFileResult,
    SftpRenameRequest,
    SftpResolveIdsRequest,
    SftpReplaceFileRequest,
    SftpReplaceFileResult,
    SftpServiceSummary,
    SftpSymlinkRequest,
)
from .models.transfers import (
    CancelTransferRequest,
    StartScpTransferRequest,
    StartTransferBatchRequest,
    StartTransferRequest,
    TransferSummary,
)
from .models.daemon import (
    DaemonDiagnostics,
    DaemonStatus,
    DaemonStopResult,
    SetDaemonLogLevelRequest,
    RestartDaemonRequest,
    StopDaemonRequest,
    OperationModeResult,
    SetOperationModeRequest,
)
from .models.host_info import HostInfoRequest, HostInfoSummary
from .models.settings import (
    GlobalSshOverrides,
    UpdateGlobalSshOverridesRequest,
)
from .models.login_profiles import (
    AssignLoginProfileRequest,
    CreateLoginProfileRequest,
    DeleteLoginProfileRequest,
    DeleteLoginProfileResult,
    LoginProfileAssignmentPreview,
    LoginProfileSnapshot,
    LoginProfileSummary,
    PreviewLoginProfileAssignmentRequest,
    PreviewLoginProfileUpdateRequest,
    LoginProfileUpdatePreview,
    SetGroupLoginProfileRequest,
    SetLoginProfileSecretRequest,
    UpdateLoginProfileRequest,
)


class SshPilotClient(Protocol):
    """Synchronous commands plus a frontend-neutral event subscription."""

    def get_capabilities(self) -> Capabilities:
        ...

    def set_operation_mode(
        self, request: SetOperationModeRequest
    ) -> OperationModeResult:
        ...

    def get_operation_mode(self) -> OperationModeResult:
        ...

    def start_broadcast_command(self, request):
        ...

    def get_broadcast_command(self, operation_id):
        ...

    def cancel_broadcast_command(self, operation_id):
        ...

    def get_plugin_setting(self, plugin_id: str, key: str, default=None):
        ...

    def set_plugin_setting(self, plugin_id: str, key: str, value) -> None:
        ...

    def subscribe_broadcast_output(self, operation_id, on_output, on_done=None):
        ...

    def list_connections(self) -> List[ConnectionSummary]:
        ...

    def get_connection_store_snapshot(self) -> ConnectionStoreSnapshot:
        ...

    def get_connection(self, connection_id: ConnectionId) -> ConnectionDetails:
        ...

    def get_connection_editor(
        self, connection_id: ConnectionId
    ) -> ConnectionEditorDetails:
        ...

    def get_effective_config(
        self, connection_id: ConnectionId
    ) -> EffectiveConfigComparison:
        ...

    def get_earlier_directives(self, host: str) -> Tuple[EarlierDirective, ...]:
        ...

    def get_inherited_auth(self, host: str) -> Tuple[EarlierDirective, ...]:
        ...

    def evaluate_ssh_config_draft(
        self, request: EvaluateSshConfigDraftRequest
    ) -> SshConfigDraftEvaluation:
        ...

    def evaluate_connection_edit(
        self, request: EvaluateConnectionEditRequest
    ) -> ConnectionEditEvaluation:
        ...

    def list_config_conflicts(self) -> Tuple[ConfigConflict, ...]:
        ...

    def list_config_syntax_errors(self) -> Tuple[ConfigSyntaxError, ...]:
        ...

    def check_unsaved_host(
        self, request: UnsavedHostCheckRequest
    ) -> UnsavedHostCheckResult:
        ...

    def get_ssh_config_text(self, file: str = "") -> SshConfigText:
        ...

    def prepare_external_terminal_launch(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        ...

    def get_launch_command(
        self, connection_id: ConnectionId
    ) -> ExternalTerminalLaunchSpec:
        ...

    def test_pre_command(
        self,
        command: str,
        timeout: int = 0,
        *,
        knock: str = "",
        hostname: str = "",
        port: int = 0,
        username: str = "",
    ) -> PreCommandTestResult:
        ...

    def run_pre_connect(self, connection_id: ConnectionId, scope_id: str) -> bool:
        """Run a connection's pre-connection steps for a frontend-owned launch."""
        ...

    def save_ssh_config_text(
        self, request: SaveSshConfigTextRequest
    ) -> SshConfigText:
        ...

    def create_connection(self, request: CreateConnectionRequest) -> ConnectionMutationResult:
        ...

    def open_transient_connection(
        self, request: CreateConnectionRequest
    ) -> ConnectionDetails:
        """Register an unsaved target; open sessions on the returned id."""
        ...

    def open_draft_test_connection(
        self, request: EvaluateSshConfigDraftRequest
    ) -> ConnectionDetails:
        """Register an unsaved target that reaches ``request.host`` as the
        SSH configuration draft would; run commands on the returned id."""
        ...

    def preview_asbru_import(self, source: str) -> AsbruImportPreview:
        ...

    def import_asbru(self, request: AsbruImportRequest) -> AsbruImportResult:
        ...

    def update_connection(
        self,
        connection_id: ConnectionId,
        request: UpdateConnectionRequest,
    ) -> ConnectionMutationResult:
        ...

    def duplicate_connection(
        self, connection_id: ConnectionId
    ) -> ConnectionMutationResult:
        ...

    def delete_connection(self, request: DeleteConnectionRequest) -> DeleteConnectionResult:
        ...

    def delete_connections(
        self, request: DeleteConnectionsRequest
    ) -> DeleteConnectionsResult:
        """Delete every listed connection in one commit, or none of them."""
        ...

    def store_connection_password(self, request: StoreConnectionPasswordRequest) -> bool:
        ...

    def set_session_connection_password(
        self, request: SetSessionConnectionPasswordRequest, password: bytearray
    ) -> bool:
        """Provide a daemon-memory-only credential through protected transport."""
        ...

    def clear_session_connection_password(
        self, request: SetSessionConnectionPasswordRequest
    ) -> bool:
        """Forget a daemon-memory-only credential without deleting persistence."""
        ...

    def has_connection_password(self, connection_id: ConnectionId) -> bool:
        ...

    def reveal_connection_password(self, connection_id: ConnectionId) -> bytearray:
        ...

    def delete_connection_password(self, request: DeleteConnectionPasswordRequest) -> bool:
        ...

    def store_key_passphrase(self, request: StoreKeyPassphraseRequest) -> bool:
        ...

    def delete_key_passphrase(self, request: DeleteKeyPassphraseRequest) -> bool:
        ...

    def has_key_passphrase(self, key_path: str) -> bool:
        ...

    def reveal_key_passphrase(self, key_path: str) -> bytearray:
        ...

    def get_plugin_secret(self, plugin_id: str, key: str) -> Optional[str]:
        ...

    def update_connection_metadata(
        self, connection_id: ConnectionId, meta: 'Dict[str, Any]'
    ) -> bool:
        ...

    def set_group_color(self, request: SetGroupColorRequest) -> bool:
        ...

    def place_group(self, request: PlaceGroupRequest) -> bool:
        ...

    def copy_connection_to_group(self, request: CopyConnectionToGroupRequest) -> bool:
        ...

    def remove_connection_from_group(
        self, request: RemoveConnectionFromGroupRequest
    ) -> bool:
        ...

    def reorder_connection(self, request: ReorderConnectionRequest) -> bool:
        ...

    def move_connections(self, request: MoveConnectionsRequest) -> bool:
        ...

    def set_connection_layout(self, request: SetConnectionLayoutRequest) -> int:
        """Replace the whole arrangement; returns the store generation after it."""
        ...

    def rename_tag(self, request: RenameTagRequest) -> int:
        ...

    def add_tag_to_connections(self, request: AddTagToConnectionsRequest) -> int:
        ...

    def assign_connection_to_group(
        self, connection_id: ConnectionId, group_id: str
    ) -> bool:
        ...

    def create_group(
        self, name: str, parent_id: str = "", color: str = ""
    ) -> Optional[str]:
        ...

    def delete_group(self, group_id: str) -> bool:
        ...

    def rename_group(self, group_id: str, new_name: str) -> bool:
        ...

    def split_connection(
        self, request: SplitConnectionRequest
    ) -> 'ConnectionMutationResult':
        ...

    def get_daemon_status(self) -> DaemonStatus:
        ...

    def get_daemon_diagnostics(self) -> DaemonDiagnostics:
        ...

    def set_daemon_log_level(self, request: SetDaemonLogLevelRequest) -> None:
        ...

    def stop_daemon(self, request: Optional[StopDaemonRequest] = None) -> DaemonStopResult:
        ...

    def restart_daemon(
        self, request: Optional[RestartDaemonRequest] = None
    ) -> DaemonStopResult:
        ...

    def check_terminal_forwards(
        self, request: CheckTerminalForwardsRequest
    ) -> List[TerminalForward]:
        ...

    def get_shared_login(self, connection_id: ConnectionId) -> SharedLogin:
        ...

    def list_sessions(self) -> List[SessionSummary]:
        ...

    def get_session(self, session_id: SessionId) -> SessionSummary:
        ...

    def open_session(self, request: OpenSessionRequest) -> SessionSummary:
        ...

    def attach_session(self, request: AttachSessionRequest) -> AttachSessionResult:
        ...

    def detach_session(self, request: DetachSessionRequest) -> None:
        ...

    def close_session(self, request: CloseSessionRequest) -> None:
        ...

    def send_terminal_input(self, request: TerminalInput) -> None:
        ...

    def acknowledge_terminal_output(self, request: TerminalOutputAck) -> None:
        ...

    def get_terminal_input_status(
        self,
        request: TerminalInputStatusRequest,
    ) -> TerminalInputStatus:
        ...

    def broadcast_terminal_input(self, request: BroadcastTerminalInputRequest) -> None:
        ...

    def claim_terminal_input(self, request: ClaimTerminalInputRequest) -> None:
        ...

    def release_terminal_input(self, request: ReleaseTerminalInputRequest) -> None:
        ...

    def resize_terminal(self, request: ResizeTerminalRequest) -> None:
        ...

    def replay_terminal(self, request: ReplayRequest) -> ReplayResult:
        ...

    def subscribe_terminal(
        self,
        session_id: SessionId,
        on_output: TerminalOutputCallback,
        *,
        on_continuity_lost: Optional[TerminalContinuityCallback] = None,
        on_eof: Optional[TerminalEofCallback] = None,
        on_error: Optional[TerminalErrorCallback] = None,
    ) -> TerminalSubscription:
        ...

    def list_interactions(self) -> List[InteractionSummary]:
        ...

    def get_interaction(self, interaction_id: InteractionId) -> InteractionSummary:
        ...

    def claim_interaction(self, interaction_id: InteractionId) -> InteractionClaim:
        ...

    def release_interaction(self, interaction_id: InteractionId) -> None:
        ...

    def respond_to_interaction(
        self,
        response: InteractionDecisionRequest,
    ) -> None:
        ...

    def cancel_interaction(self, interaction_id: InteractionId) -> None:
        ...

    def send_interaction_secret(
        self,
        interaction_id: InteractionId,
        nonce: str,
        secret: bytearray,
    ) -> None:
        ...

    def list_sftp_services(self) -> List[SftpServiceSummary]:
        ...

    def get_sftp_service(self, service_id: SftpServiceId) -> SftpServiceSummary:
        ...

    def open_sftp(self, request: OpenSftpRequest) -> SftpServiceSummary:
        ...

    def attach_sftp(self, request: AttachSftpRequest) -> SftpServiceSummary:
        ...

    def detach_sftp(self, service_id: SftpServiceId) -> None:
        ...

    def close_sftp(self, request: CloseSftpRequest) -> None:
        ...

    def sftp_list_directory(self, request: ListDirectoryRequest) -> ListDirectoryResult:
        ...

    def sftp_stat(self, request: SftpPathRequest) -> RemoteFileEntry:
        ...

    def sftp_directory_size(
        self,
        request: SftpDirectorySizeRequest,
    ) -> OperationSummary:
        ...

    def sftp_lstat(self, request: SftpPathRequest) -> RemoteFileEntry:
        ...

    def sftp_realpath(self, request: SftpPathRequest) -> str:
        ...

    def sftp_filesystem_usage(self, request: SftpPathRequest) -> SftpFilesystemUsage:
        ...

    def sftp_resolve_ids(self, request: SftpResolveIdsRequest) -> SftpIdNames:
        ...

    def sftp_readlink(self, request: SftpPathRequest) -> str:
        ...

    def sftp_read_file(self, request: SftpReadFileRequest) -> SftpReadFileResult:
        ...

    def sftp_replace_file(self, request: SftpReplaceFileRequest) -> SftpReplaceFileResult:
        ...

    def sftp_mkdir(self, request: SftpPathRequest) -> None:
        ...

    def sftp_copy(self, request: SftpCopyRequest) -> Optional[OperationSummary]:
        ...

    def sftp_rmdir(self, request: SftpPathRequest) -> None:
        ...

    def sftp_rename(self, request: SftpRenameRequest) -> None:
        ...

    def sftp_remove(
        self, request: SftpPathRequest
    ) -> Optional[Union[OperationSummary, SftpRemoveResult]]:
        ...

    def sftp_chmod(self, request: SftpChmodRequest) -> None:
        ...

    def sftp_symlink(self, request: SftpSymlinkRequest) -> None:
        ...

    def list_transfers(self) -> List[TransferSummary]:
        ...

    def get_transfer(self, transfer_id: TransferId) -> TransferSummary:
        ...

    def start_transfer(self, request: StartTransferRequest) -> TransferSummary:
        ...

    def start_scp_transfer(self, request: StartScpTransferRequest) -> TransferSummary:
        ...

    def start_transfer_batch(self, request: StartTransferBatchRequest) -> TransferSummary:
        ...

    def cancel_transfer(self, request: CancelTransferRequest) -> None:
        ...

    def list_forwards(self) -> List[ForwardSummary]:
        ...

    def get_forward(self, forward_id: ForwardId) -> ForwardSummary:
        ...
    def open_forward(self, request: OpenForwardRequest) -> ForwardSummary:

        ...

    def claim_forward(self, request: ClaimForwardRequest) -> ForwardSummary:

        ...

    def close_forward(self, request: CloseForwardRequest) -> None:
        ...

    def list_known_hosts(self) -> KnownHostsSnapshot:
        ...

    def remove_known_host_entries(
        self,
        request: RemoveKnownHostEntriesRequest,
    ) -> KnownHostsMutationResult:
        ...

    def list_keys(self, request: ListKeysRequest) -> KeyList:
        ...

    def delete_key(self, request: DeleteKeyRequest) -> DeleteKeyResult:
        ...

    def read_public_key(self, request: ReadPublicKeyRequest) -> PublicKeyResult:
        ...

    def generate_key(self, request: GenerateKeyRequest) -> GenerateKeyResult:
        ...

    def verify_key_passphrase(
        self,
        request: VerifyKeyPassphraseRequest,
    ) -> VerifyKeyPassphraseResult:
        ...

    def get_identity_providers(self) -> IdentityProviderRegistry:
        ...

    def get_identity_state(self) -> IdentityState:
        ...

    def update_identity_selection(
        self, request: UpdateIdentitySelectionRequest
    ) -> IdentityState:
        ...

    def update_identity_configuration(
        self, request: UpdateIdentityConfigurationRequest
    ) -> IdentityState:
        ...

    def list_agent_keys(self) -> AgentKeyList:
        ...

    def list_provider_agent_keys(
        self, request: ListProviderAgentKeysRequest
    ) -> AgentKeyList:
        ...

    def add_agent_key(self, request: AgentKeyMutationRequest) -> AgentKeyList:
        ...

    def remove_agent_key(self, request: AgentKeyMutationRequest) -> AgentKeyList:
        ...

    def pin_agent_key(self, request: PinAgentKeyRequest) -> PinnedAgentKey:
        ...

    def deploy_key(self, request: DeployKeyRequest) -> OperationSummary:
        ...

    def list_authorized_keys(
        self, request: ListAuthorizedKeysRequest
    ) -> AuthorizedKeyList:
        ...

    def remove_authorized_key(
        self, request: RemoveAuthorizedKeyRequest
    ) -> OperationSummary:
        ...

    def fetch_public_keys(
        self, request: FetchPublicKeysRequest
    ) -> ImportedPublicKeyList:
        ...

    def get_operation(self, operation_id: OperationId) -> OperationSummary:
        ...

    def cancel_operation(self, operation_id: OperationId) -> OperationSummary:
        ...

    def start_host_info(self, request: HostInfoRequest) -> HostInfoSummary:
        """Begin a read-only host-information probe on one connection."""
        ...

    def get_host_info(self, operation_id: OperationId) -> HostInfoSummary:
        """Read the current state and parsed result of a host-info probe."""
        ...

    def cancel_host_info(self, operation_id: OperationId) -> HostInfoSummary:
        """Cancel a host-info probe that is still running."""
        ...

    def get_global_ssh_overrides(self) -> GlobalSshOverrides:
        ...

    def update_global_ssh_overrides(
        self,
        request: UpdateGlobalSshOverridesRequest,
    ) -> GlobalSshOverrides:
        ...

    def reset_global_ssh_overrides(
        self,
        expected_revision: Optional[str] = None,
    ) -> GlobalSshOverrides:
        ...

    def get_login_profiles(self) -> LoginProfileSnapshot:
        """All login profiles plus group and connection links."""
        ...

    def create_login_profile(
        self, request: CreateLoginProfileRequest
    ) -> LoginProfileSummary:
        ...

    def update_login_profile(
        self, request: UpdateLoginProfileRequest
    ) -> LoginProfileSummary:
        """Replace a profile's settings and re-render every linked Host block."""
        ...

    def delete_login_profile(
        self, request: DeleteLoginProfileRequest
    ) -> DeleteLoginProfileResult:
        """Delete a profile, reassigning or detaching whatever used it."""
        ...

    def preview_login_profile_assignment(
        self, request: PreviewLoginProfileAssignmentRequest
    ) -> Tuple[LoginProfileAssignmentPreview, ...]:
        """Host-block settings an assignment would change, per connection."""
        ...

    def preview_login_profile_update(
        self, request: PreviewLoginProfileUpdateRequest
    ) -> LoginProfileUpdatePreview:
        """Linked connections' own values a profile edit would replace."""
        ...

    def assign_login_profile(self, request: AssignLoginProfileRequest) -> bool:
        ...

    def set_group_login_profile(self, request: SetGroupLoginProfileRequest) -> bool:
        ...

    def set_login_profile_secret(
        self,
        request: SetLoginProfileSecretRequest,
        secret: Optional[bytearray] = None,
    ) -> bool:
        """Store (protected secret transport) or clear one profile secret."""
        ...

    def get_secret_configuration(self) -> SecretConfiguration:
        ...

    def update_secret_configuration(
        self,
        request: UpdateSecretConfigurationRequest,
    ) -> SecretConfiguration:
        ...

    def get_secret_backends(self) -> SecretBackendRegistry:
        ...

    def get_secret_state(self) -> SecretBackendState:
        ...

    def update_secret_selection(
        self, backend: str, *, expected_revision: Optional[str] = None
    ) -> SecretBackendState:
        ...

    def unlock_secrets(self) -> SecretUnlockResult:
        ...

    def lock_secrets(self) -> SecretBackendState:
        ...

    def keepassxc_create_database(
        self,
        path: str,
        *,
        keyfile: Optional[str] = None,
    ) -> SecretOperationResult:
        ...

    def keepassxc_unlock(self) -> SecretOperationResult:
        ...

    def keepassxc_lock(self) -> SecretOperationResult:
        ...

    def remember_master_password(self) -> SecretOperationResult:
        ...

    def forget_master_password(self) -> SecretOperationResult:
        ...

    def bitwarden_status(self, *, force_refresh: bool = False) -> BitwardenStatus:
        ...

    def bitwarden_configure_server(self, url: str) -> BitwardenStatus:
        ...

    def bitwarden_login(
        self,
        email: str,
        *,
        twofa_method: Optional[str] = None,
    ) -> BitwardenStatus:
        ...

    def bitwarden_api_key_login(self, client_id: str) -> BitwardenStatus:
        ...

    def bitwarden_sso_login(self, identifier: Optional[str] = None) -> BitwardenStatus:
        ...

    def bitwarden_unlock(self) -> BitwardenStatus:
        ...

    def bitwarden_sync(self) -> BitwardenStatus:
        ...

    def bitwarden_lock(self) -> BitwardenStatus:
        ...

    def bitwarden_logout(self) -> BitwardenStatus:
        ...

    def rbw_status(self) -> RbwStatus:
        ...

    def rbw_configure(self, email: str, base_url: str) -> RbwStatus:
        ...

    def rbw_unlock(self) -> RbwStatus:
        ...

    def rbw_sync(self) -> RbwStatus:
        ...

    def rbw_lock(self) -> RbwStatus:
        ...

    def export_secret_backup(
        self,
        *,
        destination: str,
        connection_ids: Optional[List[str]] = None,
        options: Optional[Dict[str, Any]] = None,
        mirror_logins: bool = False,
    ) -> SecretTransferResult:
        ...

    def import_secret_backup(
        self,
        *,
        source: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> SecretTransferResult:
        ...

    def preview_backup(self, *, source: str) -> SecretTransferPreview:
        ...

    def preview_bitwarden_backup(self, *, entry_id: str) -> SecretTransferPreview:
        ...

    def preview_ssh_backup(
        self,
        *,
        connection_id: str,
        remote_dir: str,
        entry_id: str,
    ) -> SecretTransferPreview:
        ...

    def list_bitwarden_backups(self) -> List[Dict[str, str]]:
        ...

    def import_bitwarden_backup(
        self,
        *,
        entry_id: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> SecretTransferResult:
        ...

    def list_ssh_backups(
        self,
        *,
        connection_id: str,
        remote_dir: str,
    ) -> List[Dict[str, str]]:
        ...

    def import_ssh_backup(
        self,
        *,
        connection_id: str,
        remote_dir: str,
        entry_id: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> SecretTransferResult:
        ...

    def subscribe_events(self, callback: CoreEventCallback) -> Subscription:
        ...

    def close(self) -> None:
        ...
