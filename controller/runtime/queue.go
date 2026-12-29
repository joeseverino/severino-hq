package runtime

import (
	"context"
	"sync"
	"sync/atomic"
)

// queue is an applying pass's one worker of queued operations. It claims as
// the pass starts, at once each time the doorbell rings while the sweep
// reads, and once after the sweep. Rings and the sweep feed one queue, as
// controller-runtime's work queue is fed by watches and the informer's
// resync, so work asked for never waits behind a sweep. One goroutine drains
// it, so two operations never run at once.
type queue struct {
	w *Worker

	// What its drains did, read once the last has ended.
	applied         int
	stopped, failed bool
	err             error

	mu sync.Mutex
	// acting counts each kind's operations under way; acted is the kinds an
	// operation acted on while the sweep read, which each of its inventories withholds.
	acting map[ResourceKind]int
	acted  map[ResourceKind]bool
	// rung is whether the doorbell has rung since the pass began to listen.
	rung atomic.Bool
	// settling is held by each operation's report, and by the sweep from
	// choosing what it withholds until HQ has its inventory, so no reading
	// taken before an operation reaches HQ after that operation's report.
	settling sync.RWMutex
}

func (w *Worker) queue() *queue {
	return &queue{w: w, acting: map[ResourceKind]int{}, acted: map[ResourceKind]bool{}}
}

// drain applies up to ApplyLimit operations, unless an earlier drain failed
// or was stopped.
func (q *queue) drain(ctx context.Context) {
	if q.stopped || q.err != nil {
		return
	}
	applied, stopped, failed, err := q.applyQueued(ctx)
	q.applied += applied
	q.stopped, q.failed, q.err = stopped, failed, err
}

// listen drains each time the doorbell rings, until the function it returns
// is called, which waits for a drain under way.
func (q *queue) listen(ctx context.Context) func() {
	if q.w.Bell == nil {
		return func() {}
	}
	quit, ended := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(ended)
		for {
			select {
			case <-quit:
				return
			case <-ctx.Done():
				return
			case <-q.w.Bell:
				q.rung.Store(true)
				q.drain(ctx)
			}
		}
	}()
	return func() {
		close(quit)
		<-ended
	}
}

// begin and end bracket an operation on kind.
func (q *queue) begin(kind ResourceKind) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.acting[kind]++
	q.acted[kind] = true
}

func (q *queue) end(kind ResourceKind) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.acting[kind]--
}

// reads marks the sweep's reads begun: an operation under way, or one begun
// from now, has its kind withheld.
func (q *queue) reads() {
	q.mu.Lock()
	defer q.mu.Unlock()
	clear(q.acted)
	for kind, n := range q.acting {
		if n > 0 {
			q.acted[kind] = true
		}
	}
}

// settle hands HQ an inventory of the sweep's through post, each kind an
// operation acted on since the sweep began to read left out, so HQ keeps what
// that operation's report settled and an ask for the kind stands until the
// next read.
func (q *queue) settle(inventory Inventory, post func(Inventory)) {
	q.settling.Lock()
	defer q.settling.Unlock()
	q.mu.Lock()
	for kind := range q.acted {
		delete(inventory, string(kind))
	}
	q.mu.Unlock()
	post(inventory)
}

// report hands HQ an operation's report, never while the sweep settles.
func (q *queue) report(do func() error) error {
	q.settling.RLock()
	defer q.settling.RUnlock()
	return do()
}
