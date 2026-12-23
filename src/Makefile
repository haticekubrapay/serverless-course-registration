# SAM builds from this directory. Preserve the src package root for Lambda.
build-%:
	mkdir -p "$(ARTIFACTS_DIR)/src"
	cp -R __init__.py handlers models repositories services utils "$(ARTIFACTS_DIR)/src/"
	find "$(ARTIFACTS_DIR)/src" -name '*.pyc' -delete
