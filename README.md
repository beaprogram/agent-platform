# Agent Platform

A serverless AI assistant on AWS that decides when to call tools, remembers the conversation, and answers organization questions from an ingested document corpus, returning the passages it used.

[![CI](https://github.com/beaprogram/agent-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/beaprogram/agent-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/beaprogram/agent-platform)](LICENSE)

Built for CSCI 5411, Advanced Cloud Architecting, at Dalhousie University. It ran in an AWS Academy lab account, so there is no public deployment.

## The problem

A general language model does not know an organization's leave policy or expense limits, and may guess. This assistant is instructed to search the organization's own documents for those questions, to say when it finds nothing relevant, and to return the retrieved passages so a reader can check the answer.

## What it does

- **Runs a bounded agent loop.** The model chooses a tool, reads the result and continues, for at most five steps.
- **Offers three tools.** Semantic search over the corpus, the current time, and a calculator.
- **Returns evidence.** Each response carries the reply, the tool calls made, and the retrieved passages with their source and similarity score.
- **Remembers the session.** Earlier turns are read from DynamoDB with a strongly consistent query, so a follow-up sees the turn before it.
- **Ingests by upload.** A document placed under `corpus/` in S3 triggers a Lambda that splits it on sentence boundaries, embeds the chunks and stores them.
- **Requires sign-in.** API Gateway checks a Cognito token before `/chat` reaches the Lambda.

## Architecture

```mermaid
flowchart LR
    U[Browser] -- "GET /app" --> APIGW[API Gateway<br/>REST API]
    U -- "sign in" --> COG[Cognito<br/>user pool]
    U -- "POST /chat + JWT" --> APIGW
    APIGW -. "Cognito authorizer" .-> COG
    APIGW --> FE[Frontend Lambda<br/>chat page]
    APIGW --> CHAT[Chat Lambda<br/>agent loop]
    CHAT --> SESS[(DynamoDB<br/>session memory)]
    CHAT -- "search_corpus" --> VEC[(DynamoDB<br/>chunks and vectors)]
    CHAT -- "chat completions with tools" --> LLM[Groq API<br/>Llama 3.3 70B]
    CHAT -- "query embedding" --> EMB[Jina embeddings]
    S3[(S3 corpus bucket)] -- "ObjectCreated under corpus/" --> ING[Ingest Lambda<br/>chunk and embed]
    ING --> EMB
    ING --> VEC
    SM[Secrets Manager<br/>API keys] -.-> CHAT
    SM -.-> ING
```

### How a question is answered

```mermaid
sequenceDiagram
    participant U as Browser
    participant C as Chat Lambda
    participant D as DynamoDB
    participant M as Groq
    participant E as Jina
    U->>C: message and session id
    C->>D: load recent turns, save the new one
    loop at most 5 steps
        C->>M: conversation and tool definitions
        alt model asks for search_corpus
            C->>E: embed the query
            C->>D: read stored chunks
            C->>C: rank by cosine similarity, keep the top 3
        else model answers
            M-->>C: final reply
        end
    end
    C->>D: save the reply
    C-->>U: reply, tool calls and citations
```

## Technology

| Technology | Responsibility | Where |
| --- | --- | --- |
| AWS Lambda, Python 3.12 | Agent loop, ingestion and chat page | [orchestrator](orchestrator/handler.py), [ingestion](ingestion/handler.py), [frontend_lambda](frontend_lambda/handler.py) |
| API Gateway and Cognito | REST entry point and JWT authorization | [api.tf](infra/api.tf), [cognito.tf](infra/cognito.tf) |
| DynamoDB | Session turns, and document chunks with their embeddings | [storage.tf](infra/storage.tf), [rag.tf](infra/rag.tf) |
| S3 | Corpus bucket with an upload trigger, and the chat page | [ingest.tf](infra/ingest.tf), [frontend.tf](infra/frontend.tf) |
| Secrets Manager | Model and embedding API keys | [secrets.tf](infra/secrets.tf) |
| CloudWatch and X-Ray | Logs, an operations dashboard and tracing for all three Lambdas | [observability.tf](infra/observability.tf) |
| Groq and Jina | Llama 3.3 70B chat completions and `jina-embeddings-v3` vectors | [orchestrator](orchestrator/handler.py) |
| Terraform | Every AWS resource above | [infra/](infra/) |

## Engineering decisions

- **No agent framework.** The loop, tool dispatch and API calls use the standard library and `boto3`, which keeps each Lambda to one readable file. The cost is handling provider quirks directly.
- **Recovery from malformed tool calls.** Groq sometimes rejects the model's own tool call with `tool_use_failed`. The client tries up to three times, then asks for an answer without tools.
- **A calculator that cannot run code.** Expressions are parsed to a syntax tree and only listed arithmetic operators are evaluated. Tests confirm that imports and names are rejected.
- **Default sampling kept on purpose.** Setting the temperature to 0 made tool selection worse on questions that had worked, so that change was reverted. The commit history records both steps.
- **Full scan for vector search.** Every query reads all chunks and ranks them in Python. That is simple and adequate for a small corpus, and it would not scale to a large one.

## API

`POST /chat` requires a Cognito ID token in the `Authorization` header.

```json
{ "message": "How many vacation days do I get?", "session_id": "optional, returned by the first call" }
```

The response below is illustrative:

```json
{
  "session_id": "6f1c0a52-0c1e-4a57-9d0e-2f4f6f0f2b11",
  "reply": "Full-time staff receive 15 vacation days a year.",
  "tool_calls": [{ "tool": "search_corpus", "args": { "query": "vacation days" }, "result": "..." }],
  "citations": [{ "source": "corpus/handbook.txt", "score": 0.712, "text": "..." }]
}
```

A missing or overlong message (over 4,000 characters), invalid JSON or a malformed `session_id` returns `400`. A `session_id` that does not exist, or belongs to another user, returns `404` with the same body, so ids cannot be probed. A failed model call returns `502` without the provider's error text, which goes to the logs instead.

Each turn stores the caller's Cognito `sub` as `owner`. Only that user can continue the session.

## Deploy

Deploying creates AWS resources that may incur charges. The configuration expects an existing IAM role named `LabRole`, which AWS Academy provides. In another account, create an equivalent role or change [data.tf](infra/data.tf).

```bash
git clone https://github.com/beaprogram/agent-platform.git
cd agent-platform/infra
terraform init
terraform apply
```

Store the two API keys and upload a first document:

```bash
aws secretsmanager put-secret-value --secret-id agent-platform/llm-api-key --secret-string 'YOUR_LLM_KEY'
aws secretsmanager put-secret-value --secret-id agent-platform/embeddings-api-key --secret-string 'YOUR_EMBEDDINGS_KEY'
aws s3 cp handbook.txt "s3://$(terraform output -raw corpus_bucket)/corpus/handbook.txt"
```

`terraform output site_url` prints the chat page address. Run `terraform destroy` when finished.

## Tests

```bash
pip install -r requirements-dev.txt
ruff check .
AWS_DEFAULT_REGION=us-east-1 pytest -q
```

48 unit tests run with no AWS or network calls: DynamoDB and the model are replaced by in-memory fakes. They cover session ownership, input limits, calculator limits, tool failures, cosine similarity and the chunker. CI runs them with Ruff and `terraform validate` on every push. Retrieval quality and the real model are not tested automatically.

Deployment runs only when started by hand, because lab credentials are short-lived and the lab does not allow the IAM setup that GitHub OIDC needs.

## Repository layout

```text
orchestrator/      Chat Lambda: agent loop, tools, memory and retrieval
ingestion/         Ingest Lambda: chunk, embed and store
frontend_lambda/   Serves the chat page from a private bucket
frontend/          The chat page
infra/             Terraform, one file per concern
tests/             Offline unit tests
.github/           CI and the manual deployment workflow
```

## Evaluation

[`eval/`](eval) holds a fictional handbook, 30 questions labelled with the facts that answer them, and 5 questions the handbook does not cover (the agent should decline those).

```bash
python -m eval.run_eval retrieval --embedder local   # free stand-in model, runs in CI
python -m eval.run_eval retrieval --embedder jina    # the deployed model; needs JINA_API_KEY
python -m eval.run_eval answers --api-url <stack>/chat --id-token <Cognito ID token>
```

The retrieval run chunks the handbook with the production chunker and reports Recall@1/3/5 and MRR. The answers run calls a deployed stack and reports correct answers, citations that support them, answers given to uncovered questions, and latency. Only the local-model retrieval run has results so far: over 37 chunks and 30 questions, Recall@1 0.83, Recall@3 0.97 and MRR 0.91 (CI, 21 December 2026). The one question missing from the top three was about working abroad for three weeks, whose answer sits in a chunk about remote-work days. This measures the chunking and the question set with a stand-in model, not the deployed Jina model, and the handbook was written alongside the questions, so expect lower numbers on real documents. The answers run has not been executed.

## Limitations

- Retrieval has been measured only with the local stand-in model. The deployed embedding model and the quality of generated answers have not been measured.
- The number of retrieved passages is fixed at three, with no minimum similarity score.
- Terraform state is local. A shared project would use a remote backend with locking.
- All Lambdas share the lab's role, so permissions are broader than least privilege.
- Code changes reach AWS only when the manual CD workflow runs. The session-ownership and calculator limits in the repository are not live until it does.

### Permission review

| Area | Current state | Risk | Recommended change (not applied) |
| --- | --- | --- | --- |
| IAM | Every Lambda uses the AWS Academy `LabRole` | A bug in one function can reach every resource the lab role can | Separate roles per function, with DynamoDB, Secrets Manager and S3 access scoped to their own resources. The lab account cannot create roles. |
| Sign-up | Cognito allows self sign-up | Anyone can create an account and spend model tokens | Admin-created users only, or an allow-list of email domains |
| Rate limits | No API Gateway usage plan or stage throttling | One account can send unlimited requests | Stage throttling plus a usage plan per user |
| CORS | `Access-Control-Allow-Origin: *` | Low: requests carry a bearer token, not cookies, so other sites cannot borrow a session | Restrict to the CloudFront origin anyway |
| Sessions | Owner-only since this change; older sessions without an owner are refused | None found after the change | None |
| Calculator | Length, node-count, exponent and magnitude limits | None found after the change | None |

## AI-assisted development

Parts of this code were generated with AI assistance, then reviewed, tested and integrated by the author.

## License

[MIT](LICENSE)
