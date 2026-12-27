package providers

import (
	"cmp"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode"

	"go.yaml.in/yaml/v4"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A server's firewall as a list in git: firewall/<server>/paths.yml says who
// may open what there, and three files say what its names stand for, an app's
// own facts among them (firewallNames). It is only read. What it says is
// another repository's text, so each value is held to a shape and a length,
// and a list with one that has neither is a fault, never read in part.

const firewallFolder = "firewall"

const firewallTree = `file(path: "` + firewallFolder + `") ` + serverFiles

const (
	firewallPathsFile = "paths.yml"
	firewallAppsFile  = "apps.yml"
	firewallNamesFile = "names.yml"
	// The most HQ keeps of one server's list.
	firewallFileKept   = 64 << 10
	firewallPathsKept  = 200
	firewallPortsKept  = 32
	firewallNameKept   = 40
	firewallSaidKept   = 80
	firewallReasonKept = 160
)

// The two names every list may use that are no address: they are elsewhere.
const (
	firewallTailnet  = "tailnet"
	firewallInternet = "internet"
)

var firewallName = regexp.MustCompile(`^[a-z][a-z0-9]*(-[a-z0-9]+)*$`)

// oneOrMore is a value written alone or as a list.
type oneOrMore[T any] []T

func (o *oneOrMore[T]) UnmarshalYAML(node *yaml.Node) error {
	if node.Kind == yaml.SequenceNode {
		return node.Decode((*[]T)(o))
	}
	var one T
	err := node.Decode(&one)
	*o = oneOrMore[T]{one}
	return err
}

// firewallPorts is the ports of a path, or any.
type firewallPorts struct {
	any   bool
	ports oneOrMore[int]
}

func (p *firewallPorts) UnmarshalYAML(node *yaml.Node) error {
	if p.any = node.Value == "any"; p.any {
		return nil
	}
	return node.Decode(&p.ports)
}

// firewallEntry is one path as the list writes it. A key it does not know is
// refused, since it may say when or whether the path is open.
type firewallEntry struct {
	Name     string            `yaml:"name"`
	From     string            `yaml:"from"`
	To       string            `yaml:"to"`
	Port     firewallPorts     `yaml:"port"`
	Protocol oneOrMore[string] `yaml:"protocol"`
	Reason   string            `yaml:"reason"`
	Fixed    bool              `yaml:"fixed"`
}

// firewallFacts is what a name stands for, of which HQ reads what a person
// calls it, the ports it answers on and whether it has an address.
type firewallFacts struct {
	Is        string            `yaml:"is"`
	IP        oneOrMore[string] `yaml:"ip"`
	Port      oneOrMore[int]    `yaml:"port"`
	Published oneOrMore[int]    `yaml:"published"`
	app       bool
}

// firewalls is each server's list, or why its files could not be used.
func (f serverFolders) firewalls() []runtime.FirewallList {
	shared := serverFolder{}
	for _, entry := range f.Object.Entries {
		shared[entry.Name] = entry.Object.githubBlob
	}
	found := []runtime.FirewallList{}
	for _, server := range f.Object.Entries {
		files := f.folder(server.Name)
		if _, kept := files[firewallPathsFile]; !kept {
			continue
		}
		own := firewallFolder + "/" + server.Name + "/"
		names := []firewallFile{{firewallFolder + "/" + firewallNamesFile, shared[firewallNamesFile]}, {own + firewallAppsFile, files[firewallAppsFile]}, {own + firewallNamesFile, files[firewallNamesFile]}}
		list := runtime.FirewallList{Server: server.Name, Paths: []runtime.FirewallPath{}}
		paths := firewallFile{own + firewallPathsFile, files[firewallPathsFile]}
		list.Files = mapped(append(names, paths), func(file firewallFile) runtime.GitFile {
			return runtime.GitFile{Path: file.path, Object: file.blob.Oid}
		})
		if read, err := paths.firewall(names); err != nil {
			list.Fault = runtime.Line(err.Error())
		} else {
			list.Paths = read
		}
		found = append(found, list)
	}
	return found
}

// firewallFile is one file of the list, by its path in the repository.
type firewallFile struct {
	path string
	blob githubBlob
}

// firewall is every path f lists, with what the files of names say of each end,
// a later one over those before it.
func (f firewallFile) firewall(from []firewallFile) ([]runtime.FirewallPath, error) {
	names := map[string]firewallFacts{}
	for _, file := range from {
		said := map[string]firewallFacts{}
		if err := file.read(&said); err != nil {
			return nil, err
		}
		for name, facts := range said {
			facts.app = strings.HasSuffix(file.path, "/"+firewallAppsFile)
			names[name] = facts.over(names[name])
		}
	}
	var entries []firewallEntry
	if err := f.read(&entries, yaml.WithKnownFields()); err != nil {
		return nil, err
	}
	if len(entries) > firewallPathsKept {
		return nil, fmt.Errorf("%s: more than %d paths", f.path, firewallPathsKept)
	}
	paths := make([]runtime.FirewallPath, 0, len(entries))
	for at, entry := range entries {
		path, err := entry.path(names)
		if err != nil {
			return nil, fmt.Errorf("%s: path %d %w", f.path, at+1, err)
		}
		paths = append(paths, path)
	}
	return paths, nil
}

func (f firewallFile) read(into any, options ...yaml.Option) error {
	if f.blob.Oid == "" {
		return fmt.Errorf("%s is missing", f.path)
	}
	text, err := f.blob.whole(f.path)
	if err != nil {
		return err
	}
	if len(text) > firewallFileKept {
		return fmt.Errorf("%s is longer than HQ reads", f.path)
	}
	if err := yaml.Load([]byte(text), into, options...); err != nil {
		return fmt.Errorf("%s is not the YAML HQ reads: %w", f.path, err)
	}
	return nil
}

// over is what f says of a name, and what was already said of it where f says nothing.
func (f firewallFacts) over(said firewallFacts) firewallFacts {
	f.Is, f.app = cmp.Or(f.Is, said.Is), f.app || said.app
	for _, each := range []struct{ now, was *oneOrMore[int] }{{&f.Port, &said.Port}, {&f.Published, &said.Published}} {
		if len(*each.now) == 0 {
			*each.now = *each.was
		}
	}
	if len(f.IP) == 0 {
		f.IP = said.IP
	}
	return f
}

// path is an entry as HQ keeps it, its port its target's own where it names none.
func (e firewallEntry) path(names map[string]firewallFacts) (runtime.FirewallPath, error) {
	from, to := names[e.From], names[e.To]
	ports, protocols := e.Port.ports, e.Protocol
	if len(ports) == 0 && !e.Port.any {
		ports = slices.Concat(to.Port, to.Published)
	}
	if len(protocols) == 0 && !e.Port.any {
		protocols = oneOrMore[string]{"tcp"}
	}
	for _, name := range []string{e.Name, e.From, e.To} {
		if len(name) > firewallNameKept || !firewallName.MatchString(name) {
			return runtime.FirewallPath{}, errors.New("has a name HQ does not read")
		}
	}
	switch {
	case !e.Port.any && (len(ports) == 0 || len(ports) > firewallPortsKept || slices.ContainsFunc(ports, func(port int) bool { return port < 1 || port > 65535 })):
		return runtime.FirewallPath{}, fmt.Errorf("(%s) opens no port HQ can read", e.Name)
	case slices.ContainsFunc(protocols, func(protocol string) bool { return protocol != "tcp" && protocol != "udp" }):
		return runtime.FirewallPath{}, fmt.Errorf("(%s) is over neither tcp nor udp", e.Name)
	case !aLine(e.Reason, firewallReasonKept) || e.Reason == "":
		return runtime.FirewallPath{}, fmt.Errorf("(%s) has no reason of one line", e.Name)
	case !aLine(from.Is, firewallSaidKept) || !aLine(to.Is, firewallSaidKept):
		return runtime.FirewallPath{}, fmt.Errorf("(%s) leads from or to what %s says in more than a line", e.Name, firewallNamesFile)
	}
	leads := runtime.Between
	switch {
	case elsewhere(e.To, to):
		leads = runtime.Out
	case elsewhere(e.From, from):
		leads = runtime.In
	}
	return runtime.FirewallPath{
		Name: e.Name, Leads: leads, Ports: each(ports),
		Source:    runtime.FirewallEnd{Name: e.From, Said: from.Is, App: from.app},
		Target:    runtime.FirewallEnd{Name: e.To, Said: to.Is, App: to.app},
		Protocols: each(protocols), Reason: e.Reason, Fixed: e.Fixed,
	}, nil
}

// each is every value once, in order, an empty list for none.
func each[T cmp.Ordered](of []T) []T {
	return slices.Compact(slices.AppendSeq([]T{}, slices.Values(slices.Sorted(slices.Values(of)))))
}

// elsewhere is whether a name is of another machine or network: the tailnet,
// the internet, or one the list gives an address.
func elsewhere(name string, facts firewallFacts) bool {
	return name == firewallTailnet || name == firewallInternet || len(facts.IP) > 0
}

// aLine is whether text is one line of at most kept letters that all print.
func aLine(text string, kept int) bool {
	return len([]rune(text)) <= kept && !strings.ContainsFunc(text, func(r rune) bool { return !unicode.IsPrint(r) })
}
