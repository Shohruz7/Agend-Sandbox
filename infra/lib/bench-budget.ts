import * as cdk from 'aws-cdk-lib';
import * as budgets from 'aws-cdk-lib/aws-budgets';
import type { Construct } from 'constructs';

const MONTHLY_USD = 50;

/** Email alerts on this project's spend. Outlives BenchStack: billing data lags by hours. */
export class BenchBudget extends cdk.Stack {
  constructor(scope: Construct, id: string, props: cdk.StackProps & { email?: string }) {
    super(scope, id, props);
    // A parameter without a default, so the address is never in the repo or the template.
    const email = new cdk.CfnParameter(this, 'BudgetEmail', {
      type: 'String',
      description: 'Where budget alerts go',
      ...(props.email ? { default: props.email } : {}),
    });
    new budgets.CfnBudget(this, 'Budget', {
      budget: {
        budgetName: 'agent-sandbox-bench',
        budgetType: 'COST',
        timeUnit: 'MONTHLY',
        budgetLimit: { amount: MONTHLY_USD, unit: 'USD' },
        // Needs the `project` cost-allocation tag activated in Billing (CONVENTIONS).
        costFilters: { TagKeyValue: ['user:project$Agent-Sandbox'] },
      },
      notificationsWithSubscribers: [50, 80, 100].map((threshold) => ({
        notification: {
          notificationType: 'ACTUAL',
          comparisonOperator: 'GREATER_THAN',
          threshold,
          thresholdType: 'PERCENTAGE',
        },
        subscribers: [{ subscriptionType: 'EMAIL', address: email.valueAsString }],
      })),
    });
  }
}
