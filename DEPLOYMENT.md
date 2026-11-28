# Deployment

How the backend gets to production. Everything here is **manual** — there is no
CI/CD trigger, and pushing to GitHub or GitLab deploys nothing.

| Item | Value |
|---|---|
| Public API | `https://api.learnhub.id.vn` |
| Health check | `https://api.learnhub.id.vn/health` |
| AWS region | `us-east-1` |
| AWS account | `489364174213` |
| ECS cluster | `course-qa` |
| ECS service | `course-qa-be` |
| Task definition family | `course-qa-be` |
| ECR repository | `course-qa-agent-be` |
| CodeBuild project | `course-qa-be-build` |
| Source bucket | `s3://course-qa-build-489364174213/src.zip` |

## Pipeline

```
local repo  ->  src.zip  ->  S3  ->  CodeBuild  ->  ECR  ->  ECS task definition  ->  ECS service
```

CodeBuild reads `buildspec.yml` from the uploaded zip, builds the image with the
repo `Dockerfile`, and pushes it to ECR tagged with `IMAGE_TAG`. It does **not**
touch ECS — the task definition and service update are separate manual steps.

## Deploy a new image

### 1. Package the commit

`git archive` respects `.gitignore` and produces a tree with no `.git`, which is
what CodeBuild expects:

```bash
git archive --format=zip -o src.zip HEAD
aws s3 cp src.zip s3://course-qa-build-489364174213/src.zip --region us-east-1
```

### 2. Build and push the image

Pick a tag that has never been used. The ECR repository is `MUTABLE`, so reusing a
tag overwrites the old image — and any task definition still pointing at that tag
will pull the new one on its next restart, with no record of what changed:

```bash
aws codebuild start-build --project-name course-qa-be-build --region us-east-1 \
  --environment-variables-override \
    name=IMAGE_TAG,value=v11,type=PLAINTEXT \
    name=ECR_REPO_URI,value=489364174213.dkr.ecr.us-east-1.amazonaws.com/course-qa-agent-be,type=PLAINTEXT
```

Watch it until it leaves `IN_PROGRESS`:

```bash
aws codebuild batch-get-builds --ids <build-id> --region us-east-1 \
  --query 'builds[0].{status:buildStatus,phases:phases[?phaseStatus==`FAILED`].{p:phaseType,ctx:contexts[].message}}'
```

Confirm the image landed:

```bash
aws ecr describe-images --repository-name course-qa-agent-be --region us-east-1 \
  --image-ids imageTag=v11 --query 'imageDetails[0].{tags:imageTags,pushed:imagePushedAt}'
```

### 3. Register the task definition

Never build a task definition from scratch — copy the live one and change only the
image. Re-registering from an old revision silently drops every environment
variable added since, including `CORS_ORIGINS`, which breaks frontend login with
`Disallowed CORS origin`.

```bash
aws ecs describe-task-definition --task-definition course-qa-be --region us-east-1 \
  --query 'taskDefinition' --output json > td_old.json
```

Strip the read-only fields and set the new image, then register:

```bash
python - <<'PY'
import json
d = json.load(open("td_old.json"))
keep = ["family", "taskRoleArn", "executionRoleArn", "networkMode",
        "containerDefinitions", "volumes", "placementConstraints",
        "requiresCompatibilities", "cpu", "memory"]
out = {k: d[k] for k in keep if k in d}
out["containerDefinitions"][0]["image"] = \
    "489364174213.dkr.ecr.us-east-1.amazonaws.com/course-qa-agent-be:v11"
json.dump(out, open("td_new.json", "w"), indent=1)
PY

aws ecs register-task-definition --cli-input-json file://td_new.json --region us-east-1 \
  --query 'taskDefinition.{family:family,rev:revision,image:containerDefinitions[0].image}'
```

### 4. Update the service

```bash
aws ecs update-service --cluster course-qa --service course-qa-be \
  --task-definition course-qa-be:<revision> --region us-east-1
```

Wait for the rollout to finish — `COMPLETED` on the PRIMARY deployment:

```bash
aws ecs describe-services --cluster course-qa --services course-qa-be --region us-east-1 \
  --query 'services[0].deployments[0].{status:status,rollout:rolloutState,running:runningCount}'
```

### 5. Verify

```bash
curl -s https://api.learnhub.id.vn/health
# {"status":"ok",...,"components":[{"name":"db",...},{"name":"qdrant",...},{"name":"llm",...}]}
```

CORS must still allow the frontend hosts and block everything else:

```bash
for o in https://learnhub.id.vn https://course-qa-agent-fe.vercel.app https://evil.example.com; do
  printf '%-45s ' "$o"
  curl -s -o /dev/null -w '%{http_code}\n' -X OPTIONS https://api.learnhub.id.vn/api/auth/login \
    -H "Origin: $o" -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: content-type'
done
# expected: 200, 200, 400
```

## Configuration

Runtime configuration lives in the **ECS task definition environment**, not in
this repo. `CORS_ORIGINS` is a JSON array and must list every host the frontend is
served from:

```json
["https://learnhub.id.vn","https://www.learnhub.id.vn","https://course-qa-agent-fe.vercel.app"]
```

Secrets — `DATABASE_URL`, `JWT_SECRET`, `SMTP_APP_PASSWORD`, `GEMINI_API_KEY` —
live only in the task definition. Keep them out of the repo and rotate them if
they may have been exposed.

## Troubleshooting

### CodeBuild fails at PRE_BUILD on `docker pull`

```
Error while executing command: docker pull python:3.12-slim-bookworm. Reason: exit status 1
```

Docker Hub rate-limits anonymous pulls from CodeBuild. `buildspec.yml` works
around this by pulling the base image from the AWS ECR Public mirror and
re-tagging it locally:

```yaml
- docker pull public.ecr.aws/docker/library/python:3.12-slim-bookworm
- docker tag public.ecr.aws/docker/library/python:3.12-slim-bookworm python:3.12-slim-bookworm
```

If a new base image is added to the `Dockerfile`, add the same pull-and-tag pair
for it. `ghcr.io/astral-sh/uv` is not affected — it is a different registry.

### Build fails in under a minute

That is too fast to have built anything. Check which phase failed before reading
the Dockerfile — a PRE_BUILD failure is almost always the registry pull above.

### Reading the build log

The deploy IAM user (`course-qa-deploy`) has no `logs:GetLogEvents` permission, so
CloudWatch is not readable from the CLI. To see the real error, run a build with a
`--buildspec-override` that wraps the failing command in `|| echo` and uploads the
output to S3 — a failing command alone only reports `exit status 1`.

## Notes

- Each tag maps to one commit by convention. The repository is `MUTABLE`, so this
  is a rule to follow, not something ECR enforces.
- The ECS service runs a single task. `desiredCount` is `1`, so a deploy causes a
  short window with no healthy task — acceptable for this project.
- `course-qa-deploy` cannot delete ECR images (`ecr:BatchDeleteImage` denied).
  Old tags accumulate; clean them up from an account that has the permission.
