import * as cdk from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';

import { BenchBudget } from './bench-budget.ts';
import { BenchStack } from './bench-stack.ts';

/** Both stacks, tagged, with cdk-nag's rules: a finding without a written reason fails synth. */
export function buildApp(props: { budgetEmail?: string; maxHours?: number } = {}) {
  const app = new cdk.App();
  const email = props.budgetEmail ?? app.node.tryGetContext('budgetEmail');
  const hours = props.maxHours ?? Number(app.node.tryGetContext('maxHours') ?? 12);
  const bench = new BenchStack(app, 'BenchStack', {
    stackName: 'AgentSandboxBench',
    // Through CDK's deployment role: the organization's policy refuses EC2 launches that
    // CloudFormation makes with the human's own session (ADR 0014 amendment).
    synthesizer: new cdk.DefaultStackSynthesizer(),
    maxHours: hours,
  });
  const budget = new BenchBudget(app, 'BenchBudget', {
    stackName: 'AgentSandboxBudget',
    synthesizer: new cdk.LegacyStackSynthesizer(),
    email,
  });
  cdk.Tags.of(app).add('project', 'Agent-Sandbox');
  cdk.Tags.of(app).add('env', 'bench');
  cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
  return { app, bench, budget };
}
