import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import type { Construct } from 'constructs';

const UBUNTU_AMI =
  '/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id';

/** One x86 host for a few hours, reachable only through SSM (SPEC §8.1, ADR 0014). */
export class BenchStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: cdk.StackProps & { maxHours: number }) {
    super(scope, id, props);
    if (!Number.isInteger(props.maxHours) || props.maxHours < 1 || props.maxHours > 24) {
      throw new Error(`maxHours must be a whole number from 1 to 24, got ${props.maxHours}`);
    }

    const vpc = new ec2.Vpc(this, 'Vpc', {
      maxAzs: 1,
      natGateways: 0,
      subnetConfiguration: [{ name: 'public', subnetType: ec2.SubnetType.PUBLIC }],
      gatewayEndpoints: { S3: { service: ec2.GatewayVpcEndpointAwsService.S3 } },
    });
    const sg = new ec2.SecurityGroup(this, 'HostSg', {
      vpc,
      allowAllOutbound: false,
      description: 'Bench host: nothing in, HTTP(S) out',
    });
    sg.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), 'SSM, S3, GitHub, registries');
    sg.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(80), 'Ubuntu mirrors (signed packages)');

    // `cloud.py down` empties it before destroying the stack.
    const bucket = new s3.Bucket(this, 'Results', {
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      lifecycleRules: [{ expiration: cdk.Duration.days(7) }],
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const role = new iam.Role(this, 'HostRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
      ],
    });
    // The managed policy reads every parameter in the account; this host needs none.
    role.addToPolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        actions: ['ssm:GetParameter', 'ssm:GetParameters', 'ssm:GetParametersByPath'],
        resources: ['*'],
      }),
    );
    role.addToPolicy(
      new iam.PolicyStatement({
        actions: ['s3:PutObject'],
        resources: [bucket.arnForObjects('results/*')],
      }),
    );

    // The dead man's switch comes first: it must be set even if everything later fails.
    const userData = ec2.UserData.forLinux();
    userData.addCommands(`shutdown -h +${props.maxHours * 60}`);

    const disk = (gib: number) =>
      ec2.BlockDeviceVolume.ebs(gib, {
        volumeType: ec2.EbsDeviceVolumeType.GP3,
        encrypted: true,
        deleteOnTermination: true,
      });
    const host = new ec2.Instance(this, 'Host', {
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      securityGroup: sg,
      role,
      instanceType: new ec2.InstanceType('c7i.4xlarge'),
      machineImage: ec2.MachineImage.fromSsmParameter(UBUNTU_AMI),
      userData,
      // A changed lifetime must give a new host: cloud-init doesn't run user data twice.
      userDataCausesReplacement: true,
      // Stack tags don't reach the disks otherwise, so the budget would miss them.
      propagateTagsToVolumeOnCreation: true,
      // A sandbox has no network, so this is a second wall in front of the metadata service.
      httpTokens: ec2.HttpTokens.REQUIRED,
      httpPutResponseHopLimit: 1,
      instanceInitiatedShutdownBehavior: ec2.InstanceInitiatedShutdownBehavior.TERMINATE,
      blockDevices: [
        { deviceName: '/dev/sda1', volume: disk(100) },
        // Docker's volumes: XFS with project quotas (ADR 0005), made by the host setup.
        { deviceName: '/dev/sdf', volume: disk(100) },
      ],
    });

    // `cloud.py` runs commands as this role: SSM refuses them from an `aws login` session
    // (ADR 0014 amendment). It can do nothing but that, on this host only.
    const operator = new iam.Role(this, 'OperatorRole', {
      assumedBy: new iam.AccountRootPrincipal(),
    });
    operator.addToPolicy(
      new iam.PolicyStatement({
        actions: ['ssm:SendCommand'],
        resources: [
          `arn:aws:ssm:${this.region}::document/AWS-RunShellScript`,
          `arn:aws:ec2:${this.region}:${this.account}:instance/${host.instanceId}`,
        ],
      }),
    );
    operator.addToPolicy(
      new iam.PolicyStatement({
        actions: ['ssm:DescribeInstanceInformation', 'ssm:GetCommandInvocation'],
        resources: ['*'],
      }),
    );

    new cdk.CfnOutput(this, 'OperatorRoleArn', { value: operator.roleArn });
    new cdk.CfnOutput(this, 'InstanceId', { value: host.instanceId });
    new cdk.CfnOutput(this, 'BucketName', { value: bucket.bucketName });

    cdk.Validations.of(vpc).acknowledge({
      id: 'AwsSolutions-VPC7',
      reason: 'No flow logs: the VPC lives for hours, holds one host and accepts no traffic.',
    });
    cdk.Validations.of(bucket).acknowledge({
      id: 'AwsSolutions-S1',
      reason: 'No access logs: benchmark results that become public in git, gone within 7 days.',
    });
    cdk.Validations.of(role).acknowledge(
      {
        id: 'AwsSolutions-IAM4',
        reason: 'AmazonSSMManagedInstanceCore is what SSM needs; its parameter reads are denied.',
      },
      {
        id: 'AwsSolutions-IAM5',
        reason: 'The wildcard is the results/ prefix of this stack\'s own bucket, write only.',
      },
    );
    cdk.Validations.of(operator).acknowledge({
      id: 'AwsSolutions-IAM5',
      reason: 'These two read-only SSM actions have no resource-level permissions.',
    });
    cdk.Validations.of(host).acknowledge(
      {
        id: 'AwsSolutions-EC28',
        reason: 'No detailed monitoring: the benchmarks record what they need themselves.',
      },
      {
        id: 'AwsSolutions-EC29',
        reason: 'No termination protection: the host must be able to delete itself.',
      },
    );
  }
}
