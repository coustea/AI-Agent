// Package redistest 为密钥服务和 HTTP 路由测试提供同一份内存 Redis 数据。
package redistest

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Store 记录当前测试的命令结果、读写次数和最后一次 SET 的有效期。
type Store struct {
	Data           map[string]string
	TTL            time.Duration
	Gets, Sets     int
	GetErr, SetErr error
}

// Client 创建只用于当前测试的客户端，测试结束后自动关闭。
func (s *Store) Client(t *testing.T) *redis.Client {
	t.Helper()
	if s.Data == nil {
		s.Data = make(map[string]string)
	}
	client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:0"})
	client.AddHook(s)
	t.Cleanup(func() { _ = client.Close() })
	return client
}

func (s *Store) DialHook(next redis.DialHook) redis.DialHook { return next }

func (s *Store) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

// ProcessHook 拦截密钥服务用到的命令，未知命令直接让测试报错。
func (s *Store) ProcessHook(redis.ProcessHook) redis.ProcessHook {
	return func(_ context.Context, cmd redis.Cmder) error {
		args := cmd.Args()
		switch cmd.Name() {
		case "get":
			s.Gets++
			if s.GetErr != nil {
				return s.GetErr
			}
			value, ok := s.Data[args[1].(string)]
			if !ok {
				return redis.Nil
			}
			cmd.(*redis.StringCmd).SetVal(value)
		case "set":
			s.Sets++
			if s.SetErr != nil {
				return s.SetErr
			}
			s.Data[args[1].(string)] = args[2].(string)
			s.TTL = 0
			if len(args) >= 5 {
				switch args[3] {
				case "ex":
					s.TTL = time.Duration(args[4].(int64)) * time.Second
				case "px":
					s.TTL = time.Duration(args[4].(int64)) * time.Millisecond
				}
			}
			cmd.(*redis.StatusCmd).SetVal("OK")
		default:
			return fmt.Errorf("unexpected Redis command %q", cmd.Name())
		}
		return nil
	}
}
