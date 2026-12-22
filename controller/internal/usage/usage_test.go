package usage

import (
	"slices"
	"strings"
	"testing"
)

// Arguments are a form's only when every word is there and nothing is left
// over, and a refusal is the usage of the command they name alone.
func TestArgumentsAreHeldToTheFormsDeclared(t *testing.T) {
	forms := []Form{
		{"", "the unnamed run"},
		{"set NAME", "one value"},
		{"set --all", "an option"},
		{"ask unix:PATH URL", "a value after its scheme"},
		{"each NAME...", "one or more"},
		{"run IMAGE [COMMAND...]", "any words"},
	}
	for line, want := range map[string]struct {
		form   int
		values string
	}{
		"":                     {0, ""},
		"set example":          {1, "example"},
		"set --all":            {2, ""},
		"ask unix:/a http://b": {3, "/a http://b"},
		"each a b":             {4, "a b"},
		"run image":            {5, "image"},
		"run image do --it":    {5, "image do --it"},
	} {
		form, values, err := Match("example", forms, strings.Fields(line))
		if err != nil || form != want.form || strings.Join(values, " ") != want.values {
			t.Errorf("%q is form %d with %q: %v", line, form, values, err)
		}
	}
	for _, args := range [][]string{
		{"set"}, {"set", ""}, {"set", "--other"}, {"set", "a", "b"}, {"ask", "/a", "http://b"}, {"ask", "unix:", "http://b"},
		{"each"}, {"each", "a", ""}, {"run"},
	} {
		_, _, err := Match("example", forms, args)
		if err == nil {
			t.Errorf("%q was taken", args)
			continue
		}
		for _, form := range forms {
			if strings.Contains(err.Error(), form.Does) != (form.Name() == args[0]) {
				t.Errorf("%q is refused with %q", args, err)
			}
		}
	}
	if _, _, err := Match("example", forms, []string{"unknown"}); err == nil ||
		slices.ContainsFunc(forms, func(form Form) bool { return !strings.Contains(err.Error(), form.Does) }) {
		t.Errorf("an unknown command is refused with %v", err)
	}
}
