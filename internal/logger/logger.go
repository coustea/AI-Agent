package logger

import (
	"github.com/coustea/ModelGate/internal/config"
	"go.uber.org/zap"
)

func InitLogger(
	cfg *config.Config,
) (*zap.Logger, error) {
	logger, err := zap.NewDevelopment()
	if err != nil {
		return nil, err
	}
	return logger, nil
}
