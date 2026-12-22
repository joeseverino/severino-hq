// Package usage reads a program's arguments by the forms its commands are
// declared in, so what a command takes is stated once: its form is what the
// arguments are held to and what the usage prints. The flag package reads
// the options of one command, and says nothing of which command it is or of
// how many values one takes, which is all these programs ask.
package usage

import (
	"errors"
	"fmt"
	"strings"
)

// Form is one way to run a command: its words in the order they are typed.
// A lower-case word is itself; an upper-case one, or the part of one in upper
// case ("unix:PATH"), is a value, which is never empty and never an option.
// The last may be "NAME...", one value or more, or "[NAME...]", any words at
// all, as they are.
type Form struct {
	Words string
	// Does is what the usage says the form does.
	Does string
}

// Name is the command the form runs, "" for one the program runs unnamed.
func (f Form) Name() string {
	name, _, _ := strings.Cut(f.Words, " ")
	return name
}

// values is what args give the form's upper-case words, in order, when args
// are the form's.
func (f Form) values(args []string) ([]string, bool) {
	values := []string{}
	for word := range strings.FieldsSeq(f.Words) {
		if strings.HasPrefix(word, "[") {
			return append(values, args...), true
		}
		if len(args) == 0 {
			return nil, false
		}
		at := strings.IndexFunc(word, func(r rune) bool { return r >= 'A' && r <= 'Z' })
		if at < 0 {
			if args[0] != word {
				return nil, false
			}
			args = args[1:]
			continue
		}
		given := args[:1]
		if strings.HasSuffix(word, "...") {
			given = args
		}
		for _, arg := range given {
			value, ok := strings.CutPrefix(arg, word[:at])
			if !ok || value == "" || strings.HasPrefix(value, "-") {
				return nil, false
			}
			values = append(values, value)
		}
		args = args[len(given):]
	}
	return values, len(args) == 0
}

// Match is which of program's forms args are, and the values they give it.
// Arguments that are none's are refused with the usage of the command they
// name, or of every one.
func Match(program string, forms []Form, args []string) (int, []string, error) {
	named := []Form{}
	for i, form := range forms {
		if values, ok := form.values(args); ok {
			return i, values, nil
		}
		if len(args) > 0 && form.Name() == args[0] {
			named = append(named, form)
		}
	}
	if len(named) == 0 {
		named = forms
	}
	var said strings.Builder
	said.WriteString("usage:")
	for _, form := range named {
		fmt.Fprintf(&said, "\n  %s\n        %s", strings.TrimSpace(program+" "+form.Words), form.Does)
	}
	return 0, nil, errors.New(said.String())
}
