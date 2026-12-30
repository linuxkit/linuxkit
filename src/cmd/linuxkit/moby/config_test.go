package moby

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	imagespec "github.com/opencontainers/image-spec/specs-go/v1"
)

func setupInspect(t *testing.T, label ImageConfig) imagespec.ImageConfig {
	var config imagespec.ImageConfig

	labelJSON, err := json.Marshal(label)
	if err != nil {
		t.Error(err)
	}
	config.Labels = map[string]string{"org.mobyproject.config": string(labelJSON)}

	return config
}

func TestOverrides(t *testing.T) {
	idMap := map[string]uint32{}

	var yamlCaps = []string{"CAP_SYS_ADMIN"}

	var yaml = Image{
		Name:  "test",
		Image: "testimage",
		ImageConfig: ImageConfig{
			Capabilities: &yamlCaps,
		},
	}

	var labelCaps = []string{"CAP_SYS_CHROOT"}

	var label = ImageConfig{
		Capabilities: &labelCaps,
		Cwd:          "/label/directory",
	}

	inspect := setupInspect(t, label)

	oci, _, err := ConfigToOCI(&yaml, inspect, idMap)
	if err != nil {
		t.Error(err)
	}

	if !reflect.DeepEqual(oci.Process.Capabilities.Bounding, yamlCaps) {
		t.Error("Expected yaml capabilities to override but got", oci.Process.Capabilities.Bounding)
	}
	if oci.Process.Cwd != label.Cwd {
		t.Error("Expected label Cwd to be applied, got", oci.Process.Cwd)
	}
}

func TestInvalidCap(t *testing.T) {
	idMap := map[string]uint32{}

	yaml := Image{
		Name:  "test",
		Image: "testimage",
	}

	labelCaps := []string{"NOT_A_CAP"}
	var label = ImageConfig{
		Capabilities: &labelCaps,
	}

	inspect := setupInspect(t, label)

	_, _, err := ConfigToOCI(&yaml, inspect, idMap)
	if err == nil {
		t.Error("expected error, got valid OCI config")
	}
}

func TestIdMap(t *testing.T) {
	idMap := map[string]uint32{"test": 199}

	var uid interface{} = "test"
	var gid interface{} = 76

	yaml := Image{
		Name:  "test",
		Image: "testimage",
		ImageConfig: ImageConfig{
			UID: &uid,
			GID: &gid,
		},
	}

	var label = ImageConfig{}

	inspect := setupInspect(t, label)

	oci, _, err := ConfigToOCI(&yaml, inspect, idMap)
	if err != nil {
		t.Error(err)
	}

	if oci.Process.User.UID != 199 {
		t.Error("Expected named uid to work")
	}
	if oci.Process.User.GID != 76 {
		t.Error("Expected numerical gid to work")
	}
}

func TestRestart(t *testing.T) {
	str := func(s string) *string { return &s }

	tests := []struct {
		name  string
		label *Runtime
		yaml  string
		want  string
		err   string
	}{
		{name: "not set", yaml: "{}"},
		{name: "always", yaml: "{restart: always}", want: "always"},
		{name: "on failure", yaml: "{restart: on-failure}", want: "on-failure"},
		{name: "on failure with a limit", yaml: "{restart: 'on-failure:3'}", want: "on-failure:3"},
		{name: "from the image", label: &Runtime{Restart: str("always")}, yaml: "{}", want: "always"},
		{name: "image overridden", label: &Runtime{Restart: str("always")}, yaml: "{restart: no}", want: "no"},
		{name: "unknown policy", yaml: "{restart: sometimes}", err: "invalid runtime.restart"},
		{name: "unknown policy in the image", label: &Runtime{Restart: str("on-failure:x")}, yaml: "{}", err: "invalid runtime.restart"},
		{name: "always with a limit", yaml: "{restart: 'always:3'}", err: "invalid runtime.restart"},
		{name: "no restarts at all", yaml: "{restart: 'on-failure:0'}", err: "invalid runtime.restart"},
		{name: "boolean", yaml: "{restart: true}", err: "invalid configuration file"},
		{name: "with an interface", yaml: "{restart: always, interfaces: [{name: wg0, add: wireguard}]}", err: "runtime.interfaces"},
		{name: "with a bound namespace", yaml: "{restart: always, bindNS: {net: /run/netns/a}}", err: "runtime.bindNS"},
		{name: "no restart with a bound namespace", yaml: "{restart: no, bindNS: {net: /run/netns/a}}", want: "no"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var runtime Runtime
			config, err := NewConfig([]byte("services: [{name: test, image: testimage, runtime: "+tt.yaml+"}]"), nil)
			if err == nil {
				inspect := setupInspect(t, ImageConfig{Runtime: tt.label})
				_, runtime, err = ConfigToOCI(config.Services[0], inspect, map[string]uint32{})
			}
			if tt.err != "" {
				if err == nil || !strings.Contains(err.Error(), tt.err) {
					t.Fatalf("expected error %q, got %v", tt.err, err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if *runtime.Restart != tt.want {
				t.Errorf("expected restart %q, got %q", tt.want, *runtime.Restart)
			}
		})
	}
}
