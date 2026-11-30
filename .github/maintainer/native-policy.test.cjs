const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
for (const role of ['dependency-maintenance', 'librarian', 'maintainer']) {
  const source = fs.readFileSync(path.join(__dirname, `../workflows/${role}.md`), 'utf8');
  const lock = fs.readFileSync(path.join(__dirname, `../workflows/${role}.lock.yml`), 'utf8');
  test(`${role} uses Blacksmith and native publication with isolated credentials and failure gating`, () => {

    assert.match(source, /^runs-on: blacksmith-2vcpu-ubuntu-2404$/m);
    assert.match(source, /^runs-on-slim: blacksmith-2vcpu-ubuntu-2404$/m);
    const runners = [...lock.matchAll(/^    runs-on: (.+)$/gm)].map(match => match[1]);
    assert.ok(runners.length >= 6);
    assert.deepEqual([...new Set(runners)], ['blacksmith-2vcpu-ubuntu-2404']);
    assert.match(source, /GH_AW_CODEX_CONTEXT_REBUILD_CIRCUIT_BREAKER: "false"/);
    assert.match(lock, /GH_AW_CODEX_CONTEXT_REBUILD_CIRCUIT_BREAKER: "?false"?/);
    assert.doesNotMatch(source, /GH_AW_CODEX_MAX_REBUILD_FACTOR/);
    assert.match(source, /^max-ai-credits: 20$/m);
    assert.match(source, new RegExp(`^timeout-minutes: ${role === 'librarian' ? 30 : 60}$`, 'm'));
    assert.match(source, /^max-daily-ai-credits: (?:40|60)$/m);
    const publisher = lock.match(/^  safe_outputs:\n[\s\S]*?(?=^  [a-z_]+:\n|(?![\s\S]))/m)?.[0];
    assert.ok(publisher, 'missing publisher job');
    const hook = publisher.match(/      - name: Authenticate publication checkout with the publisher App\n([\s\S]*?)(?=      - name:)/)?.[1];
    assert.ok(hook, 'missing publisher checkout credential replacement');
    assert.match(hook, /token: \$\{\{ steps.safe-outputs-app-token.outputs.token \}\}/);
    assert.match(hook, /ref: \$\{\{ github.sha \}\}/);
    assert.match(hook, /persist-credentials: true/);
    assert.match(hook, /contains\(needs.agent.outputs.output_types, 'create_pull_request'\)/);
    assert.match(hook, /contains\(needs.agent.outputs.output_types, 'push_to_pull_request_branch'\)/);
    assert.ok(publisher.indexOf('id: safe-outputs-app-token') < publisher.indexOf('name: Authenticate publication checkout'));
    assert.ok(publisher.indexOf('name: Authenticate publication checkout') < publisher.indexOf('id: process_safe_outputs'));
    const encoded = publisher.match(/GH_AW_SAFE_OUTPUTS_HANDLER_CONFIG: ("[^\n]+")/);
    assert.ok(encoded, 'missing native handlers');
    const handlers = JSON.parse(JSON.parse(encoded[1]));
    assert.ok(handlers.create_pull_request, 'creation must remain enabled');
    {
      const repair = handlers.push_to_pull_request_branch;
      assert.ok(repair, 'existing PR repair must remain available');
      assert.equal(repair.target, '*');
      assert.equal(repair.fallback_as_pull_request, false, 'failed repairs must retain the existing PR identity');
      if (role !== 'dependency-maintenance') assert.deepEqual(repair.required_labels, [role]);
      const agent = lock.match(/^  agent:\n[\s\S]*?(?=^  [a-z_]+:\n|(?![\s\S]))/m)?.[0];
      assert.ok(agent, 'missing inference job');
      const permissions = agent.match(/^    permissions:\n((?:      [\w-]+: \w+(?: #[^\n]*)?\n)+)/m)?.[1];
      assert.ok(permissions, 'missing inference permissions');
      assert.doesNotMatch(permissions, /: write/, 'repair credentials must remain isolated from inference');
      const agentConfig = agent.match(/GH_AW_SAFE_OUTPUTS_CONFIG: ("[^\n]+")/);
      assert.ok(agentConfig, 'missing inference tool configuration');
      assert.deepEqual(JSON.parse(JSON.parse(agentConfig[1])).push_to_pull_request_branch, repair);
    }
    for (const handler of [handlers.create_pull_request, handlers.push_to_pull_request_branch].filter(Boolean)) assert.equal(handler.signed_commits, false, 'Git publication must preserve file modes');
    assert.match(source, /read-only: true/);
    assert.match(source, /environment: gumbot-publisher/);
    assert.match(source, /repositories: \[immich-adapter\]/);
    assert.match(source, /needs\.agent\.result == 'success' && needs\.detection\.outputs\.detection_success == 'true'/);
    assert.match(source, /default_branch_result == 'success'/);
    assert.doesNotMatch(source, /DAEMON_DELIVERY_TRUSTED|DEPENDENCY_MAINTENANCE_TRUSTED|handoff_dependency_pr|temporary_id|ai_credits_context|awf --/);
    assert.doesNotMatch(lock, /uses: gumnut-ai\/automation\/actions\/(?:daemon|dependency)-delivery/);
  });
  test(`${role} preserves native credential isolation and disabled issue reporting with v1.2.2`, () => {
    const job = name => {
      const block = lock.match(new RegExp(`^  ${name}:\\n[\\s\\S]*?(?=^  [a-z_]+:\\n|(?![\\s\\S]))`, 'm'))?.[0];
      assert.ok(block, `missing ${name} job`);
      return block;
    };
    assert.match(lock, /^permissions: \{\}$/m);
    assert.match(lock, /"compiler_version":"v1\.2\.2"/);
    assert.match(lock, /uses: github\/gh-aw\/actions\/setup@399a445fe2d8926c616b54b1b82a16b5b2be4445 # v1\.2\.2/);
    // v1.2.2 has no built-in checksum for this retained AWF version.
    assert.match(source, /^    version: v0\.28\.25$/m);
    assert.match(source, /^    checksums-sha256: de32b27da296dbfe9489080704e9aa6e89c30c7c4314f7e14297a65880622667$/m);
    const awfInstall = /install_awf_binary\.sh" v0\.28\.25 --checksums-sha256 de32b27da296dbfe9489080704e9aa6e89c30c7c4314f7e14297a65880622667/;
    assert.match(job('agent'), awfInstall);
    assert.match(job('detection'), awfInstall);
    for (const name of ['pre_activation', 'activation', 'agent', 'detection']) {
      const block = job(name);
      assert.doesNotMatch(block, /GUMBOT_PRIVATE_KEY|safe-outputs-app-token/);
      const permissions = block.match(/^    permissions:\n((?:      [\w-]+: \w+(?: #[^\n]*)?\n)+)/m)?.[1];
      if (name === 'pre_activation' && role === 'librarian') {
        // No repository checkout here; this job inherits workflow permissions: {}.
        assert.doesNotMatch(block, /^    permissions:/m);
      } else {
        assert.ok(permissions, `missing ${name} permissions`);
        assert.match(permissions, /^      contents: read(?: #.*)?$/m);
        assert.doesNotMatch(permissions, /: write/);
      }
      if (['agent', 'detection'].includes(name)) assert.doesNotMatch(block, /^    environment:/m);
    }
    for (const name of ['safe_outputs', 'conclusion']) {
      const block = job(name);
      assert.match(block, /^    environment: gumbot-publisher$/m);
      assert.match(block, /private-key: \$\{\{ secrets.GUMBOT_PRIVATE_KEY \}\}/);
      assert.match(block, /repositories: immich-adapter/);
      assert.match(block, /permission-workflows: write/);
    }
    const conclusion = job('conclusion');
    const failure = conclusion.match(/      - name: Handle agent failure\n([\s\S]*?)(?=      - name:|(?![\s\S]))/)?.[1];
    assert.ok(failure, 'missing native diagnostic handler');
    assert.match(failure, /^        if: always\(\)$/m);
    assert.match(failure, /GH_AW_FAILURE_REPORT_AS_ISSUE: "false"/);
    assert.match(failure, /github-token: \$\{\{ steps.safe-outputs-app-token.outputs.token \|\| github.token \}\}/);
    assert.match(failure, /handle_agent_failure\.cjs/);
    for (const name of ['NOOP_REPORT_AS_ISSUE', 'MISSING_TOOL_CREATE_ISSUE', 'REPORT_INCOMPLETE_CREATE_ISSUE']) {
      assert.match(conclusion, new RegExp(`GH_AW_${name}: "false"`));
    }
    for (const name of ['report-missing-tool', 'report-missing-data', 'report-incomplete']) {
      assert.match(source, new RegExp(`^  ${name}:\\n    create-issue: false$`, 'm'));
    }
    assert.doesNotMatch(source, /^  missing-(?:tool|data):/m);
    assert.match(source, /^  report-failure-as-issue: false$/m);
    assert.match(source, /^  report-failed-jobs: false$/m);
  });
}
test('direct dependency repair never opens a stacked fallback', () => {
  const source = fs.readFileSync(path.join(__dirname, '../workflows/dependency-maintenance.md'), 'utf8');
  assert.match(source, /fallback-as-pull-request: false/);
});
