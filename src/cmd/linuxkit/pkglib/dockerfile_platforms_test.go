package pkglib

import (
	"strings"
	"testing"

	"github.com/containerd/platforms"
	"github.com/moby/buildkit/frontend/dockerfile/instructions"
	"github.com/moby/buildkit/frontend/dockerfile/linter"
	"github.com/moby/buildkit/frontend/dockerfile/parser"
)

func TestDockerfileContextName(t *testing.T) {
	for input, expected := range map[string]string{
		"docker.io/linuxkit/kernel:pinned": "linuxkit/kernel:pinned",
		"linuxkit/kernel:pinned":           "linuxkit/kernel:pinned",
		"docker.io/library/alpine:latest":  "alpine",
		"alpine":                           "alpine",
		"alpine:3.21":                      "alpine:3.21",
		"localhost:5087/team/kernel:tag":   "localhost:5087/team/kernel:tag",
	} {
		t.Run(input, func(t *testing.T) {
			actual, err := dockerfileContextName(input)
			if err != nil || actual != expected {
				t.Fatalf("context name %q, %v; want %q", actual, err, expected)
			}
		})
	}
	if _, err := dockerfileContextName("invalid image name"); err == nil {
		t.Fatal("accepted an invalid context name")
	}
}

func TestDockerfileBasePlatforms(t *testing.T) {
	source := `ARG SDK
ARG ALPINE=alpine:3.21
FROM --platform=$TARGETPLATFORM ${ALPINE} AS packages
FROM --platform=$BUILDPLATFORM ${SDK} AS compiler
FROM --platform=$TARGETPLATFORM ${SDK} AS development
FROM compiler AS archive
FROM 0 AS another
FROM scratch
`
	ast, err := parser.Parse(strings.NewReader(source))
	if err != nil {
		t.Fatal(err)
	}
	stages, meta, err := instructions.Parse(ast.AST, linter.New(&linter.Config{}))
	if err != nil {
		t.Fatal(err)
	}
	sdk := "linuxkit/gcc:pinned"
	bases, err := dockerfileBases(stages, meta, map[string]*string{"SDK": &sdk}, platforms.MustParse("linux/riscv64"), platforms.MustParse("linux/arm64"), ast.EscapeToken)
	if err != nil {
		t.Fatal(err)
	}
	if len(bases) != 2 {
		t.Fatalf("registry bases: %+v", bases)
	}
	if bases[0].name != "alpine:3.21" || platforms.Format(bases[0].platforms[0]) != "linux/riscv64" {
		t.Fatalf("target package base: %+v", bases[0])
	}
	if bases[1].name != sdk || len(bases[1].platforms) != 2 || platforms.Format(bases[1].platforms[0]) != "linux/arm64" || platforms.Format(bases[1].platforms[1]) != "linux/riscv64" {
		t.Fatalf("mixed host/target compiler base: %+v", bases[1])
	}
}

func TestDockerfileBaseAutomaticArgs(t *testing.T) {
	source := `ARG TARGETARCH
ARG BUILDARCH
FROM sdk:${BUILDARCH} AS native
FROM image:${TARGETARCH}
FROM native
`
	ast, err := parser.Parse(strings.NewReader(source))
	if err != nil {
		t.Fatal(err)
	}
	stages, meta, err := instructions.Parse(ast.AST, linter.New(&linter.Config{}))
	if err != nil {
		t.Fatal(err)
	}
	bases, err := dockerfileBases(stages, meta, nil, platforms.MustParse("linux/amd64"), platforms.MustParse("linux/arm64"), ast.EscapeToken)
	if err != nil {
		t.Fatal(err)
	}
	if len(bases) != 2 || bases[0].name != "sdk:arm64" || bases[1].name != "image:amd64" {
		t.Fatalf("resolved bases: %+v", bases)
	}
}

func TestDockerfileBaseNameEqualsStageAlias(t *testing.T) {
	ast, err := parser.Parse(strings.NewReader("FROM alpine AS alpine\nFROM alpine AS final\n"))
	if err != nil {
		t.Fatal(err)
	}
	stages, meta, err := instructions.Parse(ast.AST, linter.New(&linter.Config{}))
	if err != nil {
		t.Fatal(err)
	}
	bases, err := dockerfileBases(stages, meta, nil, platforms.MustParse("linux/amd64"), platforms.MustParse("linux/arm64"), ast.EscapeToken)
	if err != nil {
		t.Fatal(err)
	}
	if len(bases) != 1 || bases[0].name != "alpine" {
		t.Fatalf("base: %+v", bases)
	}
}

func TestDockerfileAutomaticArgumentOverride(t *testing.T) {
	ast, err := parser.Parse(strings.NewReader("FROM sdk:${BUILDARCH}\n"))
	if err != nil {
		t.Fatal(err)
	}
	stages, meta, err := instructions.Parse(ast.AST, linter.New(&linter.Config{}))
	if err != nil {
		t.Fatal(err)
	}
	arch := "amd64"
	bases, err := dockerfileBases(stages, meta, map[string]*string{"BUILDARCH": &arch}, platforms.MustParse("linux/riscv64"), platforms.MustParse("linux/arm64"), ast.EscapeToken)
	if err != nil {
		t.Fatal(err)
	}
	if len(bases) != 1 || bases[0].name != "sdk:amd64" {
		t.Fatalf("base: %+v", bases)
	}
}
