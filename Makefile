.PHONY: all test clean

export MAKE_PATH ?= $(shell pwd)
export SELF ?= $(MAKE)
SHELL := /bin/bash

MAKE_FILES = ${MAKE_PATH}/Makefile

name ?= agent-portfolio
env ?= dev
port ?= 5004
tag ?= $(shell yq eval '.info.version' swagger.yaml)
hash = $(shell git rev-parse --short HEAD)

ifeq ($(env),dev)
	image_tag = $(tag)-$(hash)
	context = ${DEV_CONTEXT}
	namespace = ${DEV_NAMESPACE}
else ifeq ($(env),prod)
    image_tag = $(tag)
	context = ${PROD_CONTEXT}
	namespace = ${PROD_NAMESPACE}
else
	env := dev
endif

context:
	kubectl config use-context $(context)

## Compile the requirements.in file into requirements.txt
compile:
	cp requirements.txt requirements-dev.txt
	pip-compile requirements.in --strip-extras

## Build the docker image for the agent
build:
	@echo "\033[1;32m. . . Building Agent Portfolio API image . . .\033[1;37m\n"
	docker build --platform linux/x86_64 -t agent-portfolio:$(image_tag) .

build_no_cache:
	docker build -t agent-portfolio . --no-cache=true

publish: build
	docker tag agent-portfolio:$(image_tag) jalgraves/agent-portfolio:$(image_tag)
	docker push jalgraves/agent-portfolio:$(image_tag)

latest: build
	docker tag agent-portfolio:$(image_tag) jalgraves/agent-portfolio:latest
	docker push jalgraves/agent-portfolio:latest

redis:
	docker run -d --name red -p "6379:6379" --restart always redis

clean:
	rm -rf app/__pycache__ || true
	rm .DS_Store || true
	rm app/*.pyc

## Show available commands
help:
	@printf "Available targets:\n\n"
	@$(SELF) -s help/generate | grep -E "\w($(HELP_FILTER))"
	@printf "\n\n"

help/generate:
	@awk '/^[a-zA-Z\_0-9%:\\\/-]+:/ { \
		helpMessage = match(lastLine, /^## (.*)/); \
		if (helpMessage) { \
			helpCommand = $$1; \
			helpMessage = substr(lastLine, RSTART + 3, RLENGTH); \
			gsub("\\\\", "", helpCommand); \
			gsub(":+$$", "", helpCommand); \
			printf "  \x1b[32;01m%-35s\x1b[0m %s\n", helpCommand, helpMessage; \
		} \
	} \
	{ lastLine = $$0 }' $(MAKE_FILES) | sort -u
