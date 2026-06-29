PROJECT   = acme-mcp
REGION    = us-central1
SERVICE   = acme-mcp
REPO      = us-central1-docker.pkg.dev/$(PROJECT)/cloud-run-source-deploy/$(SERVICE)
GCLOUD    = "C:\Users\Vrishab\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"

# Bump this tag manually on each deploy (v2 → v3 → ...) so rollbacks are trivial.
TAG ?= v16

.PHONY: build push deploy smoke

## build: build the image via Cloud Build (uses Dockerfile, not Buildpacks)
build:
	$(GCLOUD) builds submit --tag $(REPO):$(TAG) --project=$(PROJECT) .

## push: alias for build (image is pushed automatically by Cloud Build)
push: build

## deploy: build + deploy to Cloud Run (the correct two-step pattern)
deploy: build
	$(GCLOUD) run deploy $(SERVICE) \
	  --image $(REPO):$(TAG) \
	  --region $(REGION) \
	  --allow-unauthenticated \
	  --project=$(PROJECT)

## smoke: quick sanity check — confirms the server is responding
smoke:
	@curl -sf -o /dev/null -w "HTTP %{http_code}\n" \
	  -X POST https://$(SERVICE)-PROJECT_NUMBER.$(REGION).run.app/mcp \
	  -H "Content-Type: application/json" \
	  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
	  && echo "Server is up" || echo "Server not responding"

## rollback: redeploy a previous tag  e.g. make rollback TAG=v2
rollback:
	$(GCLOUD) run deploy $(SERVICE) \
	  --image $(REPO):$(TAG) \
	  --region $(REGION) \
	  --allow-unauthenticated \
	  --project=$(PROJECT)
