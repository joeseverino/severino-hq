package runtime

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"testing"
)

// verdictsGolden is the verdict HQ derives for each arrangement its walk
// names (hq/platform/application/tests/test_sweep_verdicts.py), as the
// controller is sent it.
const verdictsGolden = "testdata/golden/verdicts.json"

// goldenVerdicts reads every verdict in the golden file, refusing a field
// the generated type lacks, as one HQ sends that the controller would drop.
func goldenVerdicts() (map[string]SweepVerdict, error) {
	data, err := os.ReadFile(verdictsGolden)
	if err != nil {
		return nil, err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields() //nolint:forbidigo // holds HQ's verdicts to the generated bridge types, field for field.
	verdicts := map[string]SweepVerdict{}
	err = decoder.Decode(&verdicts)
	return verdicts, err
}

// goldenVerdict is the one verdict HQ derives for arrangement.
func goldenVerdict(arrangement string) SweepVerdict {
	verdicts, err := goldenVerdicts()
	verdict, found := verdicts[arrangement]
	if err != nil || !found {
		panic("the golden verdicts hold no " + arrangement + ": " + verdictsGolden)
	}
	return verdict
}

// A pass does what each verdict HQ derives says: a verdict not due does
// nothing, and one due runs the steps it names and reads the kinds as it
// names them, by the plan it came with.
func TestASweepDoesWhatEachGoldenVerdictSays(t *testing.T) {
	verdicts, err := goldenVerdicts()
	if err != nil {
		t.Fatal(err)
	}
	for name, verdict := range verdicts {
		t.Run(name, func(t *testing.T) {
			w, b, p := newWorker()
			b.Responses["sweep-due"] = verdict
			if _, err := w.Run(t.Context()); err != nil {
				t.Fatal(err)
			}
			if !verdict.Due {
				if p.Told != nil || p.ProbeCalls != 0 || p.AnalyticsCalls != 0 {
					t.Fatalf("a pass not due read %+v, probed %d times, read analytics %d times", p.Told, p.ProbeCalls, p.AnalyticsCalls)
				}
				return
			}
			if !reflect.DeepEqual(&p.Plan, verdict.Plan) {
				t.Errorf("read by %+v, told %+v", p.Plan, verdict.Plan)
			}
			read := []ResourceKind{}
			for i, told := range p.Told {
				if asked := i == 0 && len(verdict.Read.Asked) > 0; asked && (!slices.Equal(told.Kinds, verdict.Read.Asked) || !reflect.DeepEqual(told.Subjects, verdict.Read.Subjects)) {
					t.Errorf("first read %+v, asked for %+v", told, verdict.Read)
				}
				read = append(read, told.Kinds...)
			}
			slices.Sort(read)
			if !slices.Equal(read, verdict.Read.Kinds) {
				t.Errorf("read %+v, told %+v", p.Told, verdict.Read)
			}
			probed := p.ProbeCalls != 0
			if probed != slices.Contains(verdict.Steps, SweepStepConnections) || probed && !reflect.DeepEqual(p.Carried, verdict.Carry) {
				t.Errorf("probed %t carrying %v, told %v carrying %v", probed, p.Carried, verdict.Steps, verdict.Carry)
			}
			if read := p.AnalyticsCalls != 0; read != slices.Contains(verdict.Steps, SweepStepAnalytics) {
				t.Errorf("read analytics %t, told %v", read, verdict.Steps)
			}
		})
	}
}
