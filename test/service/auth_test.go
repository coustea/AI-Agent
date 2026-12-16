package service_test

import (
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/golang-jwt/jwt/v5"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

const testJWTSecret = "0123456789abcdef0123456789abcdef"

func openTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	sqlDB.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := db.AutoMigrate(&database.User{}); err != nil {
		t.Fatal(err)
	}
	if err := database.Migrate(db); err != nil {
		t.Fatal(err)
	}
	return db
}

func validClaims(userID string) jwt.MapClaims {
	now := time.Now()
	return jwt.MapClaims{
		"sub":      userID,
		"username": "alice",
		"email":    "alice@example.com",
		"iat":      now.Unix(),
		"exp":      now.Add(time.Hour).Unix(),
	}
}

func signToken(t *testing.T, method jwt.SigningMethod, secret any, claims jwt.Claims) string {
	t.Helper()
	token, err := jwt.NewWithClaims(method, claims).SignedString(secret)
	if err != nil {
		t.Fatal(err)
	}
	return token
}

func TestVerifyJWT(t *testing.T) {
	db := openTestDB(t)
	if err := db.Create(&database.User{ID: "u-active", Username: "alice", Status: database.UserStatusActive}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&database.User{ID: "u-disabled", Username: "bob", Status: 0}).Error; err != nil {
		t.Fatal(err)
	}
	auth, err := service.NewAuthService(db, testJWTSecret)
	if err != nil {
		t.Fatal(err)
	}

	expired := validClaims("u-active")
	expired["exp"] = time.Now().Add(-time.Minute).Unix()
	noExp := validClaims("u-active")
	delete(noExp, "exp")
	emptySub := validClaims("")

	cases := []struct {
		name    string
		token   string
		wantErr error
	}{
		{"valid", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), validClaims("u-active")), nil},
		{"expired", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), expired), service.ErrInvalidToken},
		{"missing exp", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), noExp), service.ErrInvalidToken},
		{"wrong signature", signToken(t, jwt.SigningMethodHS256, []byte("wrong-secret-wrong-secret-123456"), validClaims("u-active")), service.ErrInvalidToken},
		{"hs512 rejected", signToken(t, jwt.SigningMethodHS512, []byte(testJWTSecret), validClaims("u-active")), service.ErrInvalidToken},
		{"none rejected", signToken(t, jwt.SigningMethodNone, jwt.UnsafeAllowNoneSignatureType, validClaims("u-active")), service.ErrInvalidToken},
		{"malformed", "not-a-jwt", service.ErrInvalidToken},
		{"empty sub", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), emptySub), service.ErrInvalidToken},
		{"unknown user", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), validClaims("missing")), service.ErrInvalidToken},
		{"disabled user", signToken(t, jwt.SigningMethodHS256, []byte(testJWTSecret), validClaims("u-disabled")), service.ErrUserDisabled},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			identity, err := auth.VerifyJWT(t.Context(), tc.token)
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("got err %v, want %v", err, tc.wantErr)
			}
			if tc.wantErr == nil && (identity.UserID != "u-active" || identity.Username != "alice") {
				t.Fatalf("unexpected identity: %+v", identity)
			}
			if tc.wantErr != nil && identity.UserID != "" {
				t.Fatal("failed verification returned identity")
			}
		})
	}

	if _, err := service.NewAuthService(nil, testJWTSecret); err == nil {
		t.Fatal("nil database must be rejected")
	}
	if _, err := service.NewAuthService(db, "short"); err == nil {
		t.Fatal("short secret must be rejected")
	}
}

func assertNoSecretInLogs(t *testing.T, fields map[string]any, values ...string) {
	t.Helper()
	for _, field := range fields {
		text, ok := field.(string)
		if !ok {
			text = fmt.Sprint(field)
		}
		for _, value := range values {
			if strings.Contains(text, value) {
				t.Fatalf("secret leaked in log field %q", text)
			}
		}
	}
}
