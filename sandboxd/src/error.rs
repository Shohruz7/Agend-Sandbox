//! Typed API errors with stable codes (ADR 0002).
//!
//! Codes are part of the contract: the orchestrator branches on them. Messages are for humans
//! and may change.

use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde::Serialize;

/// Every error sandboxd can return. The backend uses the same type, because the codes are the
/// contract the orchestrator sees regardless of which backend produced them.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum Error {
    #[error("{0}")]
    InvalidRequest(String),
    #[error("{0}")]
    InvalidPath(String),
    #[error("missing or invalid bearer token")]
    Unauthorized,
    #[error("{0}")]
    NotFound(String),
    #[error("{0}")]
    ImageNotFound(String),
    /// Requested limits above the configured maximums.
    #[error("{0}")]
    LimitExceeded(String),
    /// A file (or request body) larger than `max_file_bytes`.
    #[error("{0}")]
    TooLarge(String),
    #[error("{0}")]
    Capacity(String),
    #[error("{0}")]
    Backend(String),
    /// The sandbox died (and was removed) while serving the request. Same wire code as
    /// `Backend`; the variant lets the API drop it from the live table.
    #[error("{0}")]
    SandboxDied(String),
}

/// Result alias used across the crate.
pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    /// The stable machine-readable code.
    pub fn code(&self) -> &'static str {
        match self {
            Error::InvalidRequest(_) => "invalid_request",
            Error::InvalidPath(_) => "invalid_path",
            Error::Unauthorized => "unauthorized",
            Error::NotFound(_) => "not_found",
            Error::ImageNotFound(_) => "image_not_found",
            Error::LimitExceeded(_) | Error::TooLarge(_) => "limit_exceeded",
            Error::Capacity(_) => "capacity",
            Error::Backend(_) | Error::SandboxDied(_) => "backend_error",
        }
    }

    /// The HTTP status that goes with the code.
    pub fn status(&self) -> StatusCode {
        match self {
            Error::InvalidRequest(_) | Error::InvalidPath(_) => StatusCode::BAD_REQUEST,
            Error::Unauthorized => StatusCode::UNAUTHORIZED,
            Error::NotFound(_) | Error::ImageNotFound(_) => StatusCode::NOT_FOUND,
            Error::LimitExceeded(_) => StatusCode::UNPROCESSABLE_ENTITY,
            Error::TooLarge(_) => StatusCode::PAYLOAD_TOO_LARGE,
            Error::Capacity(_) => StatusCode::SERVICE_UNAVAILABLE,
            Error::Backend(_) | Error::SandboxDied(_) => StatusCode::BAD_GATEWAY,
        }
    }
}

/// Wire format: `{"code": "...", "message": "..."}`.
#[derive(Debug, Serialize)]
pub struct ErrorBody<'a> {
    pub code: &'a str,
    pub message: String,
}

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        if matches!(self, Error::Backend(_) | Error::SandboxDied(_)) {
            tracing::warn!(code = self.code(), error = %self, "request failed");
        }
        let body = ErrorBody {
            code: self.code(),
            message: self.to_string(),
        };
        (self.status(), Json(body)).into_response()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codes_and_statuses_are_stable() {
        let cases = [
            (Error::InvalidRequest("x".into()), "invalid_request", 400),
            (Error::InvalidPath("x".into()), "invalid_path", 400),
            (Error::Unauthorized, "unauthorized", 401),
            (Error::NotFound("x".into()), "not_found", 404),
            (Error::ImageNotFound("x".into()), "image_not_found", 404),
            (Error::LimitExceeded("x".into()), "limit_exceeded", 422),
            (Error::TooLarge("x".into()), "limit_exceeded", 413),
            (Error::Capacity("x".into()), "capacity", 503),
            (Error::Backend("x".into()), "backend_error", 502),
            (Error::SandboxDied("x".into()), "backend_error", 502),
        ];
        for (err, code, status) in cases {
            assert_eq!(err.code(), code);
            assert_eq!(err.status().as_u16(), status, "{code}");
        }
    }

    #[tokio::test]
    async fn renders_code_and_message_as_json() {
        let resp = Error::InvalidPath("path escapes the workspace".into()).into_response();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let bytes = axum::body::to_bytes(resp.into_body(), 1024)
            .await
            .expect("body");
        let v: serde_json::Value = serde_json::from_slice(&bytes).expect("json");
        assert_eq!(v["code"], "invalid_path");
        assert_eq!(v["message"], "path escapes the workspace");
    }
}
