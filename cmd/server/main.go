package main

import (
	"log"
	"net"
	"net/http"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/provider"
	"github.com/coustea/ModelGate/internal/relay"
	"github.com/coustea/ModelGate/internal/router"
)

func main() {
	// 加载系统配置。
	cfg, err := config.Load("config.yaml")
	if err != nil {
		log.Fatal(err)
	}

	// 加载供应商配置。
	providers, err := provider.Load("provider.json")
	if err != nil {
		log.Fatal(err)
	}

	serverConfig := cfg.App.Server
	timeout := time.Duration(serverConfig.Timeout) * time.Second

	// HTTP Transport。
	transport := http.DefaultTransport.(*http.Transport).Clone()

	// 初始化 Relay。
	relayService, err := relay.New(providers, transport)
	if err != nil {
		log.Fatal(err)
	}

	// 初始化 Gin。
	engine := router.New(relayService)

	// 构建监听地址。
	address := net.JoinHostPort(
		serverConfig.Host,
		strconv.Itoa(serverConfig.Port),
	)

	// HTTP Server。
	server := &http.Server{
		Addr:        address,
		Handler:     engine,
		ReadTimeout: timeout,
		IdleTimeout: timeout,
	}

	log.Printf("ModelGate listening on %s", address)

	if err := server.ListenAndServe(); err != nil &&
		err != http.ErrServerClosed {
		log.Fatal(err)
	}
}
