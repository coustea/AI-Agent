// usage.go 异步批量持久化模型 Token 计量记录，避免请求链路逐条写库。
package service

import (
	"errors"
	"sync"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"go.uber.org/zap"
	"gorm.io/gorm"
)

const (
	usageQueueSize   = 1024
	usageBatchSize   = 100
	usageFlushPeriod = time.Second
)

// UsageRecorder 通过有界队列接收计量记录，并由后台协程批量写入 MySQL。
type UsageRecorder struct {
	db        *gorm.DB
	log       *zap.Logger
	queue     chan database.UsageRecord
	done      chan struct{}
	closeOnce sync.Once
	mu        sync.RWMutex
	closed    bool
}

func NewUsageRecorder(db *gorm.DB, baseLog *zap.Logger) (*UsageRecorder, error) {
	if db == nil {
		return nil, errors.New("database is required")
	}
	recorder := &UsageRecorder{
		db:    db,
		log:   logger.Default(baseLog).With(zap.String("service", "usage")),
		queue: make(chan database.UsageRecord, usageQueueSize),
		done:  make(chan struct{}),
	}
	go recorder.run()
	return recorder, nil
}

// Record 将计量记录投递到队列；队列已关闭时丢弃并记录告警。
func (r *UsageRecorder) Record(record database.UsageRecord) {
	if r == nil {
		return
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	if r.closed {
		r.log.Warn("usage recorder closed; record dropped", zap.String("request_id", record.RequestID))
		return
	}
	r.queue <- record
}

// Close 关闭队列并等待后台批量写入完成，由进程退出路径调用。
func (r *UsageRecorder) Close() {
	if r == nil {
		return
	}
	r.closeOnce.Do(func() {
		r.mu.Lock()
		r.closed = true
		close(r.queue)
		r.mu.Unlock()
		<-r.done
	})
}

func (r *UsageRecorder) run() {
	defer close(r.done)
	batch := make([]database.UsageRecord, 0, usageBatchSize)
	ticker := time.NewTicker(usageFlushPeriod)
	defer ticker.Stop()

	flush := func() {
		if len(batch) == 0 {
			return
		}
		records := batch
		batch = make([]database.UsageRecord, 0, usageBatchSize)
		if err := r.db.CreateInBatches(records, usageBatchSize).Error; err != nil {
			r.log.Error("write usage records failed", zap.Int("count", len(records)), zap.Error(err))
		}
	}

	for {
		select {
		case record, ok := <-r.queue:
			if !ok {
				flush()
				return
			}
			batch = append(batch, record)
			if len(batch) >= usageBatchSize {
				flush()
			}
		case <-ticker.C:
			flush()
		}
	}
}
