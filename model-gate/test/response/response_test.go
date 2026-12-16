package response_test

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/response"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestSuccessReturnsInternalErrorWhenEncodingFails(t *testing.T) {
	rec := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(rec)
	response.Success(c, http.StatusOK, make(chan int))

	const want = `{"code":500,"message":"internal server error","data":null}`
	if rec.Code != http.StatusInternalServerError || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 500 %s", rec.Code, rec.Body.String(), want)
	}
}
