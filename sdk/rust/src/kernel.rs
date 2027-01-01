//! Per-language views of a session. Selecting a language never starts a process.
use crate::{Reply, Result, Session};

/// A supported cell language. JavaScript and TypeScript share Node.js state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum Language {
    /// Default Python interpreter.
    Python,
    /// Node.js without a type checker.
    JavaScript,
    /// Type-checked cells on Node.js.
    TypeScript,
    /// IJulia.
    Julia,
    /// Evcxr.
    Rust,
    /// iXGo with optional compiled packages.
    Go,
    /// Experimental mojokernel support.
    Mojo,
}

impl Language {
    /// The canonical CLI and MCP spelling.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Python => "python",
            Self::JavaScript => "javascript",
            Self::TypeScript => "typescript",
            Self::Julia => "julia",
            Self::Rust => "rust",
            Self::Go => "go",
            Self::Mojo => "mojo",
        }
    }
}

/// A borrowed view that shares its session's lifetime, timeout and working directory.
#[derive(Debug, Clone, Copy)]
pub struct Kernel<'a> {
    session: &'a Session,
    language: Language,
}

impl Session {
    /// Select a language without changing the default on other calls.
    pub fn kernel(&self, language: Language) -> Kernel<'_> {
        Kernel {
            session: self,
            language,
        }
    }

    /// Check every runtime without starting a kernel. If any are missing,
    /// [`crate::Error::Rejected`] carries the report in [`Reply::languages`].
    pub fn languages(&self) -> Result<Reply> {
        self.call("doctor", &["--languages"], None)
    }
}

impl Kernel<'_> {
    fn call(&self, command: &str, args: &[&str], input: Option<&str>) -> Result<Reply> {
        if self.language == Language::Python {
            return self.session.call(command, args, input);
        }
        let mut selected = vec!["--lang", self.language.as_str()];
        selected.extend_from_slice(args);
        self.session.call(command, &selected, input)
    }

    /// Check the runtime for this language.
    pub fn doctor(&self) -> Result<Reply> {
        self.session
            .call("doctor", &["--lang", self.language.as_str()], None)
    }

    /// Pipe a trusted cell to the CLI and return its text.
    pub fn execute(&self, code: &str) -> Result<String> {
        Ok(self.execute_result(code)?.text)
    }

    /// Evaluate a cell, retaining truncation and interruption details.
    pub fn execute_result(&self, code: &str) -> Result<Reply> {
        self.call("exec", &["-"], Some(code))
    }

    /// Inspect one name or list variables where the kernel supports it.
    pub fn inspect(&self, name: Option<&str>) -> Result<Reply> {
        match name {
            Some(name) => self.call("inspect", &["--", name], None),
            None => self.call("inspect", &[], None),
        }
    }

    /// Interrupt the active cell in this kernel.
    pub fn interrupt(&self) -> Result<Reply> {
        self.call("interrupt", &[], None)
    }

    /// Discard this kernel's variables. JavaScript and TypeScript reset together.
    pub fn reset(&self) -> Result<Reply> {
        self.call("reset", &[], None)
    }
}
