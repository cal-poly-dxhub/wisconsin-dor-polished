import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import { Construct } from 'constructs';
import { SessionsStack } from './sessions-stack';
import { LambdaLayersStack } from './lambda-layers-stack';
import { GraphRAGStack } from './graphrag-stack';
import { GraphRAGMessagesStack } from './graphrag-messages-stack';
import { IngestionStack } from './ingestion-stack';
import { WebAppStack } from './webapp-stack';
import { parseSsoConfig } from './sso';

export class WisconsinBotStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // The Neptune Analytics graph is NOT a CDK resource. Graphs are created and
    // loaded out of band (Fargate, `bun run refresh`) and promoted by moving
    // this pin, so a blue/green swap is a one-line context change plus a deploy
    // and a rollback is the same change in reverse. Single source of truth for
    // every consumer: the retrieval Lambda's env + IAM, and the ingestion task's
    // env + IAM. No silent fallback — a missing pin fails synth.
    const neptuneGraphId = this.node.tryGetContext('neptuneGraphId') as
      | string
      | undefined;
    if (!neptuneGraphId) {
      throw new Error(
        'Missing required CDK context "neptuneGraphId". It is normally pinned in ' +
          'infra/cdk.json; pass `-c neptuneGraphId=g-xxxxxxxx` to target another ' +
          'Neptune Analytics graph. See infra/README.md.'
      );
    }

    const lambdaLayersStack = new LambdaLayersStack(this, 'LambdaLayersStack', {
      description: 'Shared lambda layers for the Wisconsin bot.',
    });

    const graphRAGStack = new GraphRAGStack(this, 'WisconsinGraphRAGStack', {
      description:
        'Stack providing GraphRAG services (Neptune Analytics + S3).',
    });

    // Optional DOR single sign-on; absent or disabled changes nothing.
    const sso = parseSsoConfig(this.node.tryGetContext('sso'));

    const sessionsStack = new SessionsStack(this, 'WisconsinSessionsStack', {
      description:
        'Stack providing API and WebSocket session services for the Wisconsin bot.',
      chatContractsLayer: lambdaLayersStack.chatContractsLayer,
      websocketUtilsLayer: lambdaLayersStack.websocketUtilsLayer,
      rawBucketName: graphRAGStack.rawBucketName,
      workBucketName: graphRAGStack.workBucketName,
      sso,
      // The web app's origin(s) for HTTP API CORS; pinned in infra/cdk.json.
      allowedOrigins: this.node.tryGetContext('allowedOrigins'),
    });

    const graphRAGMessagesStack = new GraphRAGMessagesStack(
      this,
      'WisconsinGraphRAGMessagesStack',
      {
        description:
          'GraphRAG messaging services (agentic retrieval via EventBridge).',
        chatContractsLayer: lambdaLayersStack.chatContractsLayer,
        websocketUtilsLayer: lambdaLayersStack.websocketUtilsLayer,
        sessionsTable: sessionsStack.sessionsTable,
        chatHistoryTable: sessionsStack.chatHistoryTable,
        websocketCallbackUrl: sessionsStack.websocketCallbackUrl,
        websocketApiId: sessionsStack.websocketApiId,
        neptuneGraphId,
        rawBucketName: graphRAGStack.rawBucketName,
        faqKnowledgeBaseId: graphRAGStack.faqKnowledgeBaseId,
        faqUrlTable: graphRAGStack.faqUrlTable,
        modelConfigTable: graphRAGStack.modelConfigTable,
        costAlerts: this.node.tryGetContext('costAlerts'),
      }
    );

    const ingestionStack = new IngestionStack(this, 'WisconsinIngestionStack', {
      description:
        'Managed Fargate compute for GraphRAG ingestion pipeline.',
      rawBucketName: graphRAGStack.rawBucketName,
      workBucketName: graphRAGStack.workBucketName,
      neptuneGraphId,
    });

    sessionsStack.apiHandler.addEnvironment(
      'INGESTION_CLUSTER_ARN',
      ingestionStack.cluster.clusterArn
    );
    sessionsStack.apiHandler.addEnvironment(
      'INGESTION_TASK_DEF_ARN',
      ingestionStack.taskDefinition.taskDefinitionArn
    );
    sessionsStack.apiHandler.addEnvironment(
      'INGESTION_SUBNET_IDS',
      ingestionStack.subnetIds
    );
    sessionsStack.apiHandler.addEnvironment(
      'INGESTION_SECURITY_GROUP_ID',
      ingestionStack.securityGroupId
    );
    sessionsStack.apiHandler.addToRolePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.ALLOW,
        actions: ['ecs:RunTask'],
        resources: [ingestionStack.taskDefinition.taskDefinitionArn],
      })
    );
    sessionsStack.apiHandler.addToRolePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.ALLOW,
        actions: ['iam:PassRole'],
        resources: [
          ingestionStack.taskDefinition.taskRole!.roleArn,
          ingestionStack.taskDefinition.executionRole!.roleArn,
        ],
      })
    );

    const domainName = this.node.tryGetContext('domainName');
    const hostedZoneName = this.node.tryGetContext('hostedZoneName');
    const hostedZoneId = this.node.tryGetContext('hostedZoneId');

    const webAppStack = new WebAppStack(this, 'WisconsinWebAppStack', {
      description:
        'CloudFront + Lambda hosting for the Wisconsin bot web application.',
      userPool: sessionsStack.userPool,
      userPoolClient: sessionsStack.userPoolClient,
      httpApiUrl: sessionsStack.httpApiUrl,
      websocketApiUrl: sessionsStack.websocketApiUrl,
      domainName,
      hostedZoneName,
      hostedZoneId,
      extraEnvironment: sessionsStack.ssoFrontendEnv,
    });

    new cdk.CfnOutput(this, 'ApiBaseUrl', {
      value: sessionsStack.httpApiUrl,
      description: 'Base URL of the HTTP API',
    });

    new cdk.CfnOutput(this, 'WebSocketUrl', {
      value: sessionsStack.websocketApiUrl,
      description: 'URL of the WebSocket API',
    });

    new cdk.CfnOutput(this, 'CognitoUserPoolId', {
      value: sessionsStack.userPool.userPoolId,
      description: 'Cognito User Pool ID',
    });

    new cdk.CfnOutput(this, 'CognitoUserPoolClientId', {
      value: sessionsStack.userPoolClient.userPoolClientId,
      description: 'Cognito User Pool Client ID',
    });

    new cdk.CfnOutput(this, 'WebAppUrl', {
      value: webAppStack.distributionUrl,
      description: 'URL of the web application',
    });

    new cdk.CfnOutput(this, 'ModelConfigTableName', {
      value: graphRAGStack.modelConfigTable.tableName,
      description: 'Name of the Model Configuration DynamoDB table',
    });

    new cdk.CfnOutput(this, 'GraphRAGRawBucketName', {
      value: graphRAGStack.rawBucketName,
      description: 'S3 bucket for GraphRAG raw documents',
    });

    new cdk.CfnOutput(this, 'GraphRAGWorkBucketName', {
      value: graphRAGStack.workBucketName,
      description: 'S3 bucket for GraphRAG work data',
    });

    new cdk.CfnOutput(this, 'GraphRAGNeptuneGraphId', {
      value: neptuneGraphId,
      description:
        'Neptune Analytics Graph ID this deployment targets (pinned via the ' +
        '"neptuneGraphId" CDK context; not a resource of this stack)',
    });

    new cdk.CfnOutput(this, 'GraphRAGFaqKnowledgeBaseId', {
      value: graphRAGStack.faqKnowledgeBaseId,
      description: 'FAQ Bedrock Knowledge Base ID (GraphRAG)',
    });

    new cdk.CfnOutput(this, 'GraphRAGFaqBucketName', {
      value: graphRAGStack.faqBucketName,
      description: 'S3 bucket for FAQ documents (GraphRAG)',
    });

    new cdk.CfnOutput(this, 'GraphRAGFaqDataSourceId', {
      value: graphRAGStack.faqDataSourceId,
      description: 'FAQ Bedrock KB Data Source ID (GraphRAG)',
    });

    // Read by tools/stack_setup.py and tools/ingestion/ops/extract_faq_qa_pairs.py.
    new cdk.CfnOutput(this, 'GraphRAGFaqUrlTableName', {
      value: graphRAGStack.faqUrlTable.tableName,
      description: 'DynamoDB table mapping normalized FAQ question to its URL',
    });

    new cdk.CfnOutput(this, 'IngestionClusterArn', {
      value: ingestionStack.cluster.clusterArn,
      description: 'Ingestion ECS Cluster ARN',
    });

    new cdk.CfnOutput(this, 'IngestionTaskDefinitionArn', {
      value: ingestionStack.taskDefinition.taskDefinitionArn,
      description: 'Ingestion Fargate Task Definition ARN',
    });

    // The ingestion outputs are read by the refresh CLI (tools/ingestion/refresh.py)
    // and the image build (tools/ingestion/docker/build_and_push.sh).
    new cdk.CfnOutput(this, 'IngestionSubnetIds', {
      value: ingestionStack.subnetIds,
      description: 'Public subnet IDs for ingestion Fargate tasks',
    });

    new cdk.CfnOutput(this, 'IngestionSecurityGroupId', {
      value: ingestionStack.securityGroupId,
      description: 'Security group ID for ingestion Fargate tasks',
    });

    new cdk.CfnOutput(this, 'IngestionRepositoryUri', {
      value: ingestionStack.repositoryUri,
      description: 'ECR repository URI for the ingestion image',
    });
  }
}
