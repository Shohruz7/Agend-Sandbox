import assert from 'node:assert/strict';
import { test } from 'node:test';

import { Match, Template } from 'aws-cdk-lib/assertions';

import { buildApp } from '../lib/app.ts';

const { bench, budget } = buildApp();
const template = Template.fromStack(bench);

test('no NAT gateway, one public subnet, an S3 gateway endpoint', () => {
  template.resourceCountIs('AWS::EC2::NatGateway', 0);
  template.resourceCountIs('AWS::EC2::Subnet', 1);
  template.hasResourceProperties('AWS::EC2::VPCEndpoint', { VpcEndpointType: 'Gateway' });
});

test('nothing can connect in, and there is no SSH key', () => {
  template.resourceCountIs('AWS::EC2::SecurityGroupIngress', 0);
  for (const sg of Object.values(template.findResources('AWS::EC2::SecurityGroup'))) {
    assert.equal(sg.Properties.SecurityGroupIngress, undefined);
    assert.deepEqual(
      sg.Properties.SecurityGroupEgress.map((r: { FromPort: number }) => r.FromPort),
      [443, 80],
    );
  }
  template.resourceCountIs('AWS::EC2::KeyPair', 0);
  for (const host of Object.values(template.findResources('AWS::EC2::Instance'))) {
    assert.equal(host.Properties.KeyName, undefined);
  }
});

test('the host ends itself, disks included', () => {
  template.hasResourceProperties('AWS::EC2::Instance', {
    InstanceInitiatedShutdownBehavior: 'terminate',
    UserData: { 'Fn::Base64': '#!/bin/bash\nshutdown -h +720' },
    BlockDeviceMappings: [
      Match.objectLike({ Ebs: Match.objectLike({ DeleteOnTermination: true, Encrypted: true }) }),
      Match.objectLike({ Ebs: Match.objectLike({ DeleteOnTermination: true, Encrypted: true }) }),
    ],
  });
  assert.throws(() => buildApp({ maxHours: 48 }), /maxHours/);
});

test('instance metadata needs IMDSv2 and one hop', () => {
  const options = { HttpTokens: 'required', HttpPutResponseHopLimit: 1 };
  const [where] = [...Object.values(template.findResources('AWS::EC2::Instance'))].map(
    (h) => h.Properties.MetadataOptions,
  );
  if (where) assert.partialDeepStrictEqual(where, options);
  else {
    template.hasResourceProperties('AWS::EC2::LaunchTemplate', {
      LaunchTemplateData: { MetadataOptions: options },
    });
  }
});

test('the bucket is private, expires in 7 days and goes with the stack', () => {
  template.hasResource('AWS::S3::Bucket', {
    DeletionPolicy: 'Delete',
    Properties: {
      LifecycleConfiguration: { Rules: [{ ExpirationInDays: 7, Status: 'Enabled' }] },
      PublicAccessBlockConfiguration: { BlockPublicAcls: true, RestrictPublicBuckets: true },
    },
  });
});

test('the host may only write results, and reads no parameters', () => {
  template.hasResourceProperties('AWS::IAM::Policy', {
    PolicyDocument: {
      Statement: [
        Match.objectLike({
          Effect: 'Deny',
          Action: ['ssm:GetParameter', 'ssm:GetParameters', 'ssm:GetParametersByPath'],
        }),
        Match.objectLike({ Effect: 'Allow', Action: 's3:PutObject' }),
      ],
    },
  });
});

test('the operator role may only run shell commands, on this host', () => {
  template.hasResourceProperties('AWS::IAM::Policy', {
    PolicyDocument: {
      Statement: [
        {
          Action: 'ssm:SendCommand',
          Effect: 'Allow',
          Resource: [
            { 'Fn::Join': ['', Match.arrayWith(['::document/AWS-RunShellScript'])] },
            { 'Fn::Join': ['', Match.arrayWith([{ Ref: Match.stringLikeRegexp('^Host') }])] },
          ],
        },
        {
          Action: ['ssm:DescribeInstanceInformation', 'ssm:GetCommandInvocation'],
          Effect: 'Allow',
          Resource: '*',
        },
      ],
    },
  });
});

test('the disks carry the tags too', () => {
  template.hasResourceProperties('AWS::EC2::Instance', { PropagateTagsToVolumeOnCreation: true });
});

test('host and bucket carry the project and env tags', () => {
  const tags = Match.arrayWith([
    { Key: 'env', Value: 'bench' },
    { Key: 'project', Value: 'Agent-Sandbox' },
  ]);
  template.hasResourceProperties('AWS::EC2::Instance', { Tags: tags });
  template.hasResourceProperties('AWS::S3::Bucket', { Tags: tags });
});

test('the budget alerts at 50, 80 and 100%, with no address in the template', () => {
  const t = Template.fromStack(budget);
  const [b] = Object.values(t.findResources('AWS::Budgets::Budget'));
  assert.deepEqual(
    b.Properties.NotificationsWithSubscribers.map(
      (n: { Notification: { Threshold: number } }) => n.Notification.Threshold,
    ),
    [50, 80, 100],
  );
  t.hasParameter('BudgetEmail', { Default: Match.absent() });
});
