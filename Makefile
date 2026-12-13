.PHONY: render-platform render-apps render-prod-platform render-prod-apps
render-platform:
	kubectl kustomize environments/local/platform
render-apps:
	kubectl kustomize environments/local/apps
render-prod-platform:
	kubectl kustomize environments/production/platform
render-prod-apps:
	kubectl kustomize environments/production/apps
