import * as cdk from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';

import { BenchBudget } from './bench-budget.ts';
import { BenchStack } from './bench-stack.ts';

/** Both stacks, tagged, with cdk-nag's rules: a finding without a written reason fails synth. */
export function buildApp(props: { budgetEmail?: string; maxHours?: number } = {}) {
  const app = new cdk.App();
  // No assets, so no CDK bootstrap is needed (ADR 0014).
  const synthesizer = () => new cdk.LegacyStackSynthesizer();
  const email = props.budgetEmail ?? app.node.tryGetContext('budgetEmail');
  const hours = props.maxHours ?? Number(app.node.tryGetContext('maxHours') ?? 12);
  const bench = new BenchStack(app, 'BenchStack', {
    stackName: 'AgentSandboxBench',
    synthesizer: synthesizer(),
    maxHours: hours,
  });
  const budget = new BenchBudget(app, 'BenchBudget', {
    stackName: 'AgentSandboxBudget',
    synthesizer: synthesizer(),
    email,
  });
  cdk.Tags.of(app).add('project', 'Agent-Sandbox');
  cdk.Tags.of(app).add('env', 'bench');
  cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
  return { app, bench, budget };
}
