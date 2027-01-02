// v1.6.3 Batch A (P0-A): Real e.tools Capability Route & Prompt De-noising (CAP-01..CAP-04)
// Verifies:
//   CAP-01: DE with no shell/MCP in e.tools receives RETURN_STRUCTURED_PROPOSAL_TO_CHIEF (no conflicting CLI MUST activate, no tt_bin leak)
//   CAP-02: Missing/unknown e.tools, advertised-but-unverified MCP, denied tools, and non-DE roles stay UNKNOWN/conservative
//   CAP-03: Verified dynamic MCP path yields DIRECT_VERIFIED_MCP only for VERIFIED DE; static/unverified MCP cannot claim DIRECT
//   CAP-04: Legitimate Rust/EDA shell commands are never penalized as harness self-probes; repeated harness probes get soft reminder only
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {
  buildStaticEnvironmentSnapshot,
  extractAdvertisedTools,
  renderEnvironmentContextPrompt,
  resolveCapabilityRoute,
} from '../.opencode/plugins/thinktank-runtime/environment-context.mjs';
import {createExplorationController} from '../.opencode/plugins/thinktank-runtime/exploration-control.mjs';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v163-cap-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 10000,
  }));
}

function makeFakeHost(dir, hostId = 'host-v163-a') {
  const toolHooks = {};
  const sessionHooks = {};
  const ctx = {
    app: {version: '2.5.0', instanceID: hostId},
    location: {directory: dir},
    tool: {hook: async (n, fn) => { toolHooks[n] = fn; return {dispose: async () => {}}; }},
    session: {hook: async (n, fn) => { sessionHooks[n] = fn; return {dispose: async () => {}}; }},
    event: {subscribe: () => ({[Symbol.asyncIterator]() { return {next: () => new Promise(() => {})}; }})},
  };
  return {ctx, toolHooks, sessionHooks};
}

try {
  // Architectural invariants: DE stays strictly read-only, opencode.json has no static global MCP
  const deMd = readFileSync(join(REPO, '.opencode', 'agents', 'decision-expert.md'), 'utf8');
  assert.match(deMd, /\{action:\s*edit,\s*resource:\s*"\*",\s*effect:\s*deny\}/);
  assert.match(deMd, /\{action:\s*shell,\s*resource:\s*"\*",\s*effect:\s*deny\}/);
  assert.doesNotMatch(deMd, /action:\s*shell.*effect:\s*allow/);
  const ocJson = JSON.parse(readFileSync(join(REPO, '.opencode', 'opencode.json'), 'utf8'));
  assert.equal(ocJson.mcp, undefined, 'opencode.json must NOT statically enable a shared-actor global MCP');

  // Unit tests for extractAdvertisedTools across shapes
  assert.deepEqual(extractAdvertisedTools(undefined), {known: false, rawShape: 'missing', tools: [], deniedTools: []});
  assert.deepEqual(extractAdvertisedTools(null), {known: false, rawShape: 'missing', tools: [], deniedTools: []});
  assert.deepEqual(extractAdvertisedTools(12345), {known: false, rawShape: 'unknown', tools: [], deniedTools: []});
  const arrInv = extractAdvertisedTools([
    {name: 'read'},
    {function: {name: 'subagent'}},
    {name: 'shell', effect: 'deny'},
    {name: 'coord_policy_decision_submit', disabled: true},
  ]);
  assert.equal(arrInv.known, true);
  assert.deepEqual(arrInv.tools, ['read', 'subagent']);
  assert.deepEqual(arrInv.deniedTools, ['shell', 'coord_policy_decision_submit']);
  const objInv = extractAdvertisedTools({
    read: true,
    grep: {effect: 'allow'},
    shell: false,
    edit: 'deny',
  });
  assert.equal(objInv.known, true);
  assert.deepEqual(objInv.tools, ['read', 'grep']);
  assert.deepEqual(objInv.deniedTools, ['shell', 'edit']);

  const envSnap = buildStaticEnvironmentSnapshot({
    workspaceRoot: tmp,
    hostVersion: '2.5.0',
    hostInstanceId: 'host-a',
    coord: {enabled: true, ttPath: TT, projectId: 'proj-cap'},
    worktreeId: 'wt-cap',
  });
  assert.notEqual(envSnap.tools.decision_submit, 'AVAILABLE_VIA_MCP_OR_TT_BIN');

  // CAP-01: Real DE with only read/grep/subagent (no shell, no MCP) -> RETURN_STRUCTURED_PROPOSAL_TO_CHIEF
  const capDeNoMcp = resolveCapabilityRoute({
    sessionId: 'ses-de-1',
    role: 'decision-expert',
    roleRevision: 1,
    identityStatus: 'VERIFIED',
    hostInstanceId: 'host-a',
    advertisedTools: [{name: 'read'}, {name: 'grep'}, {name: 'subagent'}],
    envSnap,
    trustedMcpVerified: false,
  });
  assert.equal(capDeNoMcp.decision_submit_route, 'RETURN_STRUCTURED_PROPOSAL_TO_CHIEF');
  assert.equal(capDeNoMcp.reason_code, 'DE_NO_DIRECT_SUBMIT_TOOL');
  assert.equal(capDeNoMcp.permission_state.shell, 'deny');
  assert.equal(capDeNoMcp.permission_state.edit, 'deny');
  const dePrompt = renderEnvironmentContextPrompt({
    envSnap,
    identityRec: {role: 'decision-expert', status: 'VERIFIED', roleRevision: 1},
    capabilityRoute: capDeNoMcp,
  });
  assert.ok(dePrompt.includes('DECISION_PROPOSAL'), 'DE prompt must specify strict DECISION_PROPOSAL JSON block');
  assert.ok(dePrompt.includes('Do NOT search for tools/tt'), 'DE prompt must forbid searching tools/tt / cli.py / policy.py');
  assert.ok(!dePrompt.includes(`tt_bin=${TT}`), 'DE prompt must NOT leak tt_bin header for searching');
  assert.ok(!dePrompt.includes('MUST be activated via MCP'), 'DE prompt must NOT contain conflicting MUST activate MCP/CLI instruction');
  assert.ok(!dePrompt.includes('activate-policy'), 'DE prompt must NOT instruct DE to run activate-policy CLI');

  // CAP-02: Missing e.tools, advertised-but-unverified MCP, and non-DE roles
  const capDeUnknown = resolveCapabilityRoute({
    sessionId: 'ses-de-unk',
    role: 'decision-expert',
    roleRevision: 1,
    identityStatus: 'VERIFIED',
    advertisedTools: undefined,
    envSnap,
  });
  assert.equal(capDeUnknown.tool_inventory_known, false);
  assert.equal(capDeUnknown.decision_submit_route, 'UNKNOWN');
  assert.equal(capDeUnknown.reason_code, 'TOOL_INVENTORY_UNKNOWN');

  const capDeUnverifiedMcp = resolveCapabilityRoute({
    sessionId: 'ses-de-unv',
    role: 'decision-expert',
    roleRevision: 1,
    identityStatus: 'VERIFIED',
    advertisedTools: [{name: 'read'}, {name: 'coord_policy_decision_submit'}],
    envSnap,
    trustedMcpVerified: false,
  });
  assert.equal(capDeUnverifiedMcp.decision_submit_route, 'RETURN_STRUCTURED_PROPOSAL_TO_CHIEF');
  assert.equal(capDeUnverifiedMcp.reason_code, 'MCP_IDENTITY_UNVERIFIED_FALLBACK_PROPOSAL');

  const capBuilderWithMcp = resolveCapabilityRoute({
    sessionId: 'ses-bld-1',
    role: 'builder',
    roleRevision: 1,
    identityStatus: 'VERIFIED',
    advertisedTools: [{name: 'read'}, {name: 'edit'}, {name: 'shell'}, {name: 'coord_policy_decision_submit'}],
    envSnap,
    trustedMcpVerified: true,
  });
  assert.equal(capBuilderWithMcp.decision_submit_route, 'UNAVAILABLE', 'Non-DE role must NEVER get DIRECT_VERIFIED_MCP');
  assert.equal(capBuilderWithMcp.permission_state.mcp_decision_submit, 'denied_for_role');

  const capChiefMonitor = resolveCapabilityRoute({
    sessionId: 'ses-mon-1',
    role: 'chief',
    roleRevision: 1,
    identityStatus: 'VERIFIED',
    advertisedTools: [{name: 'read'}, {name: 'shell'}],
    envSnap,
    chiefMode: 'monitor',
  });
  assert.equal(capChiefMonitor.decision_submit_route, 'UNAVAILABLE');
  assert.equal(capChiefMonitor.reason_code, 'MONITOR_READ_ONLY');

  // CAP-03: Only VERIFIED DE + advertised MCP + trustedMcpVerified===true -> DIRECT_VERIFIED_MCP
  const capDeVerifiedMcp = resolveCapabilityRoute({
    sessionId: 'ses-de-mcp',
    role: 'decision-expert',
    roleRevision: 2,
    identityStatus: 'VERIFIED',
    advertisedTools: [{name: 'read'}, {name: 'thinktank:coord_policy_decision_submit'}],
    envSnap,
    trustedMcpVerified: true,
  });
  assert.equal(capDeVerifiedMcp.decision_submit_route, 'DIRECT_VERIFIED_MCP');
  assert.equal(capDeVerifiedMcp.reason_code, 'VERIFIED_DYNAMIC_MCP_SUBMIT');

  // Unverified identity DE even with trustedMcpVerified=true must NOT get DIRECT_VERIFIED_MCP
  const capDePendingId = resolveCapabilityRoute({
    sessionId: 'ses-de-pend',
    role: 'decision-expert',
    roleRevision: 0,
    identityStatus: 'PENDING',
    advertisedTools: [{name: 'coord_policy_decision_submit'}],
    envSnap,
    trustedMcpVerified: true,
  });
  assert.notEqual(capDePendingId.decision_submit_route, 'DIRECT_VERIFIED_MCP');

  // CAP-04: Normal Rust / EDA shell commands never trigger wasted probe streak; repeated Harness probes do (soft only)
  const ec = createExplorationController({
    workspaceRoot: '/tmp/biz',
    harnessDir: '/opt/opencode/.opencode/plugins/thinktank-runtime',
    isHarnessWorkspace: false,
    softThreshold: 3,
  });
  for (const cmd of [
    'cargo check --all-targets',
    'cargo test --lib',
    'innovus -no_gui -files run.tcl',
    'pt_shell -f sta.tcl',
    'git diff --stat',
    'env -u PYTHONHOME python3 -B /opt/tt coord decision-ref submit --project p1 --proposal-id PROP-1',
  ]) {
    const res = ec.record('s-eda', 'shell', {command: cmd});
    assert.equal(res.classification, 'build_or_test', `Legitimate command should be classified productive/build_or_test: ${cmd}`);
    assert.equal(res.advisory, null);
  }
  assert.equal(ec.stats('s-eda').harnessSelfProbes, 0);
  // 3 consecutive Harness self-probes -> soft reminder emitted, non-blocking
  ec.record('s-eda', 'read', {path: '/opt/opencode/.opencode/plugins/thinktank-runtime/runtime.mjs'});
  ec.record('s-eda', 'read', {path: '/opt/opencode/.opencode/plugins/thinktank-runtime/coord-client.mjs'});
  const third = ec.record('s-eda', 'read', {path: '/opt/opencode/.opencode/plugins/thinktank-runtime/identity-resolver.mjs'});
  assert.ok(third.advisory && third.advisory.includes('Harness/runtime self-probes'));
  assert.equal(ec.stats('s-eda').harnessSelfProbes, 3);

  // Runtime integration: Chief vs DE session.context emits capability_route_resolved and role-honest prompts
  const coordHome = join(tmp, 'coord');
  const bizRepo = join(tmp, 'biz-repo');
  mkdirSync(bizRepo, {recursive: true});
  execFileSync('git', ['init', '-q', bizRepo]);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.email', 't@example.com']);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.name', 'Test']);
  writeFileSync(join(bizRepo, 'Cargo.toml'), '[package]\nname = "demo"\nversion = "0.1.0"\n');
  execFileSync('git', ['-C', bizRepo, 'add', '.']);
  execFileSync('git', ['-C', bizRepo, 'commit', '-qm', 'init']);

  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  tt(['coord', 'register-project', '--root', bizRepo, '--project-id', 'proj-cap'], env);

  const host = makeFakeHost(bizRepo);
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    coordHome,
    coordProject: 'proj-cap',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  // Chief turn -> REQUEST_TRUSTED_ACTIVATION with proposal submit command
  const chiefSys = [];
  host.sessionHooks.context({
    sessionID: 'ses-chief-a', agent: 'chief', turnID: 't1',
    system: chiefSys, messages: [], tools: [{name: 'read'}, {name: 'subagent'}, {name: 'shell'}],
  });
  const chiefText = chiefSys.map(x => x?.text || '').join('\n');
  assert.match(chiefText, /decision_submit:REQUEST_TRUSTED_ACTIVATION\(CHIEF_CONTROLLED_PROPOSAL_ACTIVATION\)/);
  assert.match(chiefText, /coord decision-ref submit --project proj-cap --proposal-id/);

  // DE turn -> RETURN_STRUCTURED_PROPOSAL_TO_CHIEF without tt_bin leak
  const deSys = [];
  host.sessionHooks.context({
    sessionID: 'ses-de-a', agent: 'decision-expert', turnID: 't1',
    system: deSys, messages: [], tools: [{name: 'read'}, {name: 'grep'}, {name: 'subagent'}],
  });
  const deText = deSys.map(x => x?.text || '').join('\n');
  assert.match(deText, /decision_submit:RETURN_STRUCTURED_PROPOSAL_TO_CHIEF\(DE_NO_DIRECT_SUBMIT_TOOL\)/);
  assert.match(deText, /STRICTLY READ-ONLY/);
  assert.ok(!deText.includes(`tt_bin=${TT}`));

  // Verify capability_route_resolved telemetry emitted for both sessions without leaking secrets
  const capEvs = events.filter(e => e.kind === 'capability_route_resolved');
  assert.equal(capEvs.length, 2);
  assert.equal(capEvs[0].decisionSubmitRoute, 'REQUEST_TRUSTED_ACTIVATION');
  assert.equal(capEvs[1].decisionSubmitRoute, 'RETURN_STRUCTURED_PROPOSAL_TO_CHIEF');
  assert.equal(capEvs[1].role, 'decision-expert');

  await cleanup();
  console.log('test-v163-batch-a-capability PASS (CAP-01..CAP-04)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}
