package providers

import (
	"maps"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// glanced is a machine read over SSH, one read through Docker and one whose
// Docker Portainer cannot reach, with the weather. A request it has no answer
// for is one the glance should not have made.
func glanced(t *testing.T) *estate {
	sample := func(name string, first, second uint64) replies {
		const fixture = "docker-stats-one-shot-cgroup2.json"
		request := dockerAPI + strings.TrimPrefix(oneShotStats(name), "/")
		return replies{request: []byte(`{"$body":` + statsFixture(t, fixture, "2026-10-31T12:00:00Z", first) +
			`,"$then":{"` + request + `":` + statsFixture(t, fixture, "2026-10-31T12:00:00.2Z", second) + `}}`)}
	}
	e := newEstate(t, replies{
		"GET portainer.example.com/api/endpoints": []byte(`[
			{"Id":1,"Name":"local","URL":"unix:///var/run/docker.sock","Type":1,"Status":1},
			{"Id":2,"Name":"edge","URL":"tcp://192.0.2.9:9001","Type":2,"Status":1},
			{"Id":3,"Name":"down","URL":"tcp://192.0.2.30:9001","Type":2,"Status":2}]`),
		dockerAPI + "info": []byte(`{"NCPU":4,"MemTotal":8589934592}`),
		dockerAPI + strings.TrimPrefix(glanceDiskUsage, "/"): []byte(`{"LayersSize":1073741824,"Volumes":[{"UsageData":{"Size":1073741824}},{"UsageData":{"Size":-1}},{}],"BuildCache":[{"Size":1073741824}]}`),
		dockerAPI + "containers/json?all=false":              []byte(`[{"Id":"a"},{"Id":"b"}]`),
		"ssh edge python3 -":                                 []byte(`{"cpu_percent":12.6,"cores":8,"load_1m":0.42,"memory_used":1,"memory_total":2,"storage_used":3,"storage_total":4}`),
		"GET weather.example.com/points/40.0000,-75.0000":    []byte(`{"properties":{"forecastHourly":"https://weather.example.com/hourly","relativeLocation":{"properties":{"city":"Example","state":"PA"}}}}`),
		"GET weather.example.com/hourly": []byte(`{"properties":{"periods":[
			{"startTime":"2026-07-01T14:00:00-04:00","temperature":70.5,"temperatureUnit":"F","probabilityOfPrecipitation":{"value":60}},
			{"startTime":"2026-07-01T15:00:00-04:00","probabilityOfPrecipitation":{"value":null}}]}}`),
		"GET weather.example.com/alerts/active?point=40.0000,-75.0000": []byte(`{"features":[{"properties":{"event":"Heat Advisory","headline":"Hot","severity":"Moderate"}}]}`),
	},
		// A core and a half over the window, after a lifetime of heavy use.
		sample("a", 900_000_000_000, 900_300_000_000),
		// Half a core.
		sample("b", 5_000_000_000, 5_100_000_000))
	return e
}

func (e *estate) glance(t *testing.T) (map[string]runtime.GlanceObservationMachine, *runtime.GlanceObservationWeather) {
	t.Helper()
	found, err := e.controller().Glance(t.Context(), runtime.GlancePlan{
		Panels: []runtime.GlancePanelID{runtime.GlancePanelIDInfrastructure, runtime.GlancePanelIDWeather},
		Targets: runtime.GlancePlanTargets{
			Infrastructure: []runtime.GlanceMachineTarget{{Key: "edge", Connections: []string{"edge"}}, {Key: estateMachine}, {Key: "down"}},
			Weather:        runtime.GlanceWeatherTarget{Point: " 40, -75 ", Endpoint: "https://weather.example.com"},
		},
	})
	if err != nil || len(found) != 2 {
		t.Fatalf("%+v, %v", found, err)
	}
	machines := map[string]runtime.GlanceObservationMachine{}
	for _, machine := range found[0].Machines {
		machines[machine.Key] = machine
	}
	return machines, found[1].Weather
}

// The glance reads its panels, its machines and a machine's containers at
// once, each machine one way, and a container's CPU over the window between
// two samples. The bubble's clock moves only once every request waits.
func TestTheGlanceReadsEachMachineAndTheWeather(t *testing.T) {
	e := glanced(t)
	inflight, peak := 0, 0
	refuse := e.refuse
	e.refuse = func(ask asked) bool {
		inflight++
		if strings.Contains(ask.request, "/stats?") {
			peak = max(peak, inflight)
		}
		e.mu.Unlock()
		time.Sleep(time.Millisecond)
		e.mu.Lock()
		inflight--
		return refuse(ask)
	}
	synctest.Test(t, func(t *testing.T) {
		machines, weather := e.glance(t)
		if host := machines["edge"].Host; host == nil || *host != (runtime.GlanceObservationHost{CPUPercent: 12.6, Cores: 8, Load1M: 0.42, MemoryUsed: 1, MemoryTotal: 2, StorageUsed: 3, StorageTotal: 4}) {
			t.Errorf("%+v", machines["edge"])
		}
		// Two cores busy of four is half the machine; the storage is the
		// layers, the measured volume and the build cache.
		if docker := machines[estateMachine].Docker; docker == nil || docker.CPUPercent != 50 || docker.MemoryUsed != 2*153092096 || docker.Storage != 3*1073741824 {
			t.Errorf("%+v", docker)
		}
		if machines["down"].RefreshFailed != "network" {
			t.Errorf("%+v", machines["down"])
		}
		if weather.City != "Example" || weather.Point != "40.0000,-75.0000" || len(weather.Hours) != 2 || len(weather.Alerts) != 1 || weather.Alerts[0].Headline != "Hot" {
			t.Fatalf("%+v", weather)
		}
		// The hour is the instant the Weather Service names, in its own offset.
		if hour := weather.Hours[0]; !hour.Start.Equal(time.Date(2026, 7, 1, 18, 0, 0, 0, time.UTC)) || *hour.Temperature != 70.5 || hour.Chance != 60 || weather.Hours[1].Chance != 0 {
			t.Errorf("%+v", weather.Hours)
		}
	})
	if peak < 2 {
		t.Error("containers were sampled one at a time")
	}
}

// A request refused marks its own panel with the class, so HQ keeps the last
// good reading and says why this one is missing.
func TestARefusedGlanceSaysItsClass(t *testing.T) {
	e := glanced(t)
	synctest.Test(t, func(t *testing.T) { e.glance(t) })
	for _, request := range slices.Compact(slices.Sorted(slices.Values(e.requests()))) {
		for _, bad := range refusalsOf(request) {
			own := glanced(t)
			bad.fault.request = request
			own.fault = &bad.fault
			var machines map[string]runtime.GlanceObservationMachine
			var weather *runtime.GlanceObservationWeather
			synctest.Test(t, func(t *testing.T) { machines, weather = own.glance(t) })
			said, other := weather.RefreshFailed, ""
			for _, machine := range slices.Collect(maps.Values(machines)) {
				if machine.Key != "down" {
					other = max(other, machine.RefreshFailed)
				}
			}
			if !strings.Contains(request, "weather") {
				said, other = other, said
			}
			if bad.classes != nil && !slices.Contains(bad.classes, runtime.FailureClass(said)) || said == "" || other != "" {
				t.Errorf("%s of %s is %q, beside %q", bad.how, request, said, other)
			}
		}
	}
}

func TestTheWeatherIsReadAtOnePoint(t *testing.T) {
	r := glanced(t).controller()
	for point, want := range map[string]string{
		"40":         "the weather location must be latitude,longitude",
		"north,west": "the weather location is not numeric",
		"91,0":       "the weather location is outside valid coordinates",
	} {
		if _, err := r.weatherGlance(t.Context(), runtime.GlanceWeatherTarget{Point: point, Endpoint: "https://weather.example.com"}); err == nil || err.Error() != want {
			t.Errorf("%s: %v", point, err)
		}
	}
	if _, err := r.weatherGlance(t.Context(), runtime.GlanceWeatherTarget{Point: "40,-75"}); err == nil {
		t.Error("a plan naming no weather API was read")
	}
}
