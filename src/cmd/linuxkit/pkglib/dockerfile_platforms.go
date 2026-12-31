package pkglib

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/containerd/platforms"
	dockerreference "github.com/distribution/reference"
	"github.com/moby/buildkit/frontend/dockerfile/instructions"
	"github.com/moby/buildkit/frontend/dockerfile/shell"
	imagespec "github.com/opencontainers/image-spec/specs-go/v1"
)

type dockerfileBase struct {
	name      string
	platforms []imagespec.Platform
}

// Dockerfile named-context keys use the frontend's familiar name, even when FROM
// uses a fully qualified registry reference. A default :latest is also removed.
func dockerfileContextName(name string) (string, error) {
	named, err := dockerreference.ParseNormalizedNamed(name)
	if err != nil {
		return "", err
	}
	return strings.TrimSuffix(dockerreference.FamiliarString(named), ":latest"), nil
}

// dockerfileBases resolves FROM platforms with the same automatic arguments as
// the Dockerfile frontend. Internal stages and scratch are not registry images.
func dockerfileBases(stages []instructions.Stage, meta []instructions.ArgCommand, args map[string]*string, target, build imagespec.Platform, escape rune) ([]dockerfileBase, error) {
	values := map[string]string{}
	for prefix, platform := range map[string]imagespec.Platform{"TARGET": target, "BUILD": build} {
		values[prefix+"PLATFORM"] = platforms.Format(platform)
		values[prefix+"OS"] = platform.OS
		values[prefix+"ARCH"] = platform.Architecture
		values[prefix+"VARIANT"] = platform.Variant
	}
	for key, value := range args {
		if _, automatic := values[key]; automatic && value != nil {
			values[key] = *value
		}
	}
	lex := shell.NewLex(escape)
	expand := func(value string) (string, error) {
		env := make([]string, 0, len(values))
		for key, value := range values {
			env = append(env, key+"="+value)
		}
		result, _, err := lex.ProcessWord(value, shell.EnvsFromSlice(env))
		return result, err
	}
	for _, command := range meta {
		for _, arg := range command.Args {
			if override, ok := args[arg.Key]; ok && override != nil {
				values[arg.Key] = *override
			} else if arg.Value != nil {
				value, err := expand(*arg.Value)
				if err != nil {
					return nil, err
				}
				values[arg.Key] = value
			}
		}
	}
	aliases := map[string]bool{}
	var bases []dockerfileBase
	for i, stage := range stages {
		name, err := expand(stage.BaseName)
		if err != nil {
			return nil, err
		}
		// FROM alpine AS alpine is an external base, not a self-reference.
		baseIsStage := aliases[strings.ToLower(name)]
		if stage.Name != "" {
			aliases[strings.ToLower(stage.Name)] = true
		}
		aliases[strconv.Itoa(i)] = true
		if baseIsStage || strings.EqualFold(name, "scratch") {
			continue
		}
		if name == "" {
			return nil, fmt.Errorf("empty Dockerfile base image %q", stage.BaseName)
		}
		platform := target
		if stage.Platform != "" {
			value, err := expand(stage.Platform)
			if err != nil {
				return nil, err
			}
			platform, err = platforms.Parse(value)
			if err != nil {
				return nil, fmt.Errorf("invalid FROM platform %q: %w", value, err)
			}
		}
		platform = platforms.Normalize(platform)
		index := -1
		for i := range bases {
			if bases[i].name == name {
				index = i
				break
			}
		}
		if index < 0 {
			bases = append(bases, dockerfileBase{name: name})
			index = len(bases) - 1
		}
		found := false
		for _, existing := range bases[index].platforms {
			if platforms.Format(existing) == platforms.Format(platform) {
				found = true
				break
			}
		}
		if !found {
			bases[index].platforms = append(bases[index].platforms, platform)
		}
	}
	return bases, nil
}
