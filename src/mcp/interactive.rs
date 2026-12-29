//! Optional human-facing features. Approval is a confirmation for MCP verify
//! only. The trusted Python and shell interfaces still have user permissions.
use super::{CLIENT_CAPS, Dispatch, Protocol, Shape, error_response, tool_response};
use crate::setup::skill::BUNDLED;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::time::{Duration, Instant};

struct Review {
    issued: Instant,
    name: String,
    digest: Value,
    as_task: bool,
}

/// Request state is an opaque reference into this connection. No client-provided
/// command, digest or expiry is ever interpreted as an approval.
#[derive(Default)]
pub(super) struct Approvals {
    pending: HashMap<String, Review>,
    grants: HashMap<String, Value>,
}

pub(super) fn rules_enabled() -> bool {
    std::env::var("IRIPPYBOX_VERIFY_APPROVAL").as_deref() == Ok("1")
        && std::env::var("IRIPPYBOX_VERIFY_RULES").is_ok_and(|rules| !rules.trim().is_empty())
}

fn may_remember(name: &str) -> bool {
    rules_enabled()
        && std::env::var("IRIPPYBOX_VERIFY_RULES")
            .is_ok_and(|rules| rules.split(',').any(|entry| entry.trim() == name))
}

impl Approvals {
    pub(super) fn revoke(&mut self, name: &str) -> Value {
        self.pending.retain(|_, review| review.name != name);
        let removed = self.grants.remove(name).is_some();
        json!({"ok":true,"revoked":removed,"text":"Cleared matching approvals and pending requests on this connection."})
    }

    pub(super) fn check(
        &mut self,
        id: Value,
        protocol: Protocol,
        params: &Value,
        call: &mut Value,
        dispatch: &Dispatch,
    ) -> Option<Value> {
        let retry = params.get("requestState").is_some() || params.get("inputResponses").is_some();
        if !retry
            && std::env::var_os("IRIPPYBOX_VERIFY_APPROVAL").as_deref()
                != Some(std::ffi::OsStr::new("1"))
        {
            return None;
        }
        if protocol != Protocol::Modern
            || !params["_meta"][CLIENT_CAPS]["elicitation"]["form"].is_object()
        {
            return Some(json!({"jsonrpc":"2.0","id":id,"error":{
                "code":-32021,"message":"Verification requires a modern MCP client with form elicitation",
                "data":{"requiredCapabilities":{"elicitation":{"form":{}}}}
            }}));
        }
        self.pending
            .retain(|_, review| review.issued.elapsed() < Duration::from_secs(300));
        let name = call["name"].as_str().unwrap_or_default().to_owned();
        let as_task = super::tasks::available() && super::tasks::enabled(params);
        if retry {
            let Some(review) = params["requestState"]
                .as_str()
                .and_then(|key| self.pending.remove(key))
                .filter(|review| review.name == name && review.as_task == as_task)
            else {
                return Some(error_response(
                    id,
                    -32602,
                    "Unknown, changed or expired review",
                    None,
                ));
            };
            let answer = &params["inputResponses"]["verify"];
            if answer["action"] != "accept" || answer["content"]["allow"] != true {
                return Some(tool_response(
                    id,
                    json!({"ok":false,"text":"Verification not approved"}),
                    protocol,
                    Shape::Fields,
                ));
            }
            if answer["content"]["remember"] == true && may_remember(&name) {
                self.grants.insert(name.clone(), review.digest.clone());
            }
            call["digest"] = review.digest;
            return None;
        }
        if self.pending.len() >= 32 {
            return Some(error_response(id, -32025, "Too many pending reviews", None));
        }
        let recipe = dispatch(
            json!({"op":"verify","session":call["session"],"name":call["name"],"describe":true}),
            None,
        );
        if recipe["ok"] != true {
            return Some(tool_response(id, recipe, protocol, Shape::Fields));
        }
        if let Some(digest) = self.grants.get(&name) {
            if *digest == recipe["recipe"]["digest"] && may_remember(&name) {
                call["digest"] = digest.clone();
                return None;
            }
            self.grants.remove(&name);
        }
        let Ok(token) = crate::events::nonce() else {
            return Some(error_response(
                id,
                -32603,
                "Unable to allocate review",
                None,
            ));
        };
        let message = format!(
            "Allow verify to run recipe {} once in {} using the {} profile?\nRecipe SHA-256: {}\nCommand: {}\nInputs: {}",
            call["name"],
            std::env::current_dir().unwrap_or_default().display(),
            crate::profile::name(),
            recipe["recipe"]["digest"],
            recipe["command"],
            recipe["inputs"]
        );
        self.pending.insert(
            token.clone(),
            Review {
                issued: Instant::now(),
                name: name.clone(),
                digest: recipe["recipe"]["digest"].clone(),
                as_task,
            },
        );
        let mut reply = protocol.response(
            id,
            json!({
                "requestState":token,
                "inputRequests":{"verify":{"method":"elicitation/create","params":{
                    "mode":"form","message":message,
                    "requestedSchema":{"type":"object","properties":{
                        "allow":{"type":"boolean","title":"Allow this command once","default":false}
                    },"required":["allow"]}
                }}}
            }),
            false,
        );
        reply["result"]["resultType"] = json!("input_required");
        if may_remember(&name) {
            reply["result"]["inputRequests"]["verify"]["params"]["requestedSchema"]["properties"]
                ["remember"] = json!({"type":"boolean","default":false,
                       "title":"Allow this exact recipe on this connection until revoked with revoke_verification"});
        }
        Some(reply)
    }
}

const UI: &str = "io.modelcontextprotocol/ui";
const MIME: &str = "text/html;profile=mcp-app";
const URI: &str = "ui://irippybox/dashboard.html";

#[test]
fn expired_review_rejects_acceptance_before_dispatch() {
    let mut approvals = Approvals::default();
    approvals.pending.insert(
        "expired".into(),
        Review {
            issued: Instant::now() - Duration::from_secs(301),
            name: "check".into(),
            digest: json!("original"),
            as_task: false,
        },
    );
    let mut call = json!({"name":"check"});
    let params = json!({"_meta":{(CLIENT_CAPS):{"elicitation":{"form":{}}}},
        "requestState":"expired","inputResponses":{"verify":{"action":"accept","content":{"allow":true}}}});
    let result = approvals
        .check(json!(1), Protocol::Modern, &params, &mut call, &|_, _| {
            panic!("expired approval dispatched")
        })
        .unwrap();
    assert_eq!(result["error"]["code"], -32602);
    assert!(approvals.pending.is_empty());
    assert!(call.get("digest").is_none());
}

pub(super) fn supports_ui(capabilities: &Value) -> bool {
    capabilities["extensions"][UI]["mimeTypes"]
        .as_array()
        .is_some_and(|types| types.iter().any(|v| v == MIME))
}

pub(super) fn dashboard(ui: bool) -> Value {
    // Only the page shows logs and names. Other clients get the text of resume.
    let description = if ui {
        "Review live jobs, logs, Python names and the handoff."
    } else {
        "Review job state, progress and the current handoff, like resume. Use inspect for Python names and result for logs."
    };
    let mut tool = json!({
        "name":"dashboard","description":description,
        "inputSchema":{"type":"object","properties":{},"additionalProperties":false}
    });
    if ui {
        tool["_meta"]["ui"] = json!({"resourceUri":URI,"visibility":["model","app"]});
    }
    tool
}

fn skill_uri(name: &str) -> String {
    format!("skill://{name}/SKILL.md")
}

fn skill_entry((name, body): (&str, &str)) -> Value {
    // Both bundled documents have two plain, single-line frontmatter fields.
    let description = body
        .lines()
        .nth(2)
        .and_then(|line| line.strip_prefix("description: "))
        .expect("bundled skill must have a description");
    let uri = skill_uri(name);
    json!({
        "uri":uri,
        "frontmatter":{"name":name,"description":description},
        "resources":[{"uri":uri,"size":body.len(),"digest":format!("sha256:{:x}", Sha256::digest(body))}]
    })
}

pub(super) fn resources(id: Value, method: &str, params: &Value, protocol: Protocol) -> Value {
    // URIs select embedded bytes only. No filesystem, Python or outgoing server access.
    let value = match method {
        "skills/list" => json!({"skills":BUNDLED.map(skill_entry)}),
        "resources/list" => {
            let mut resources = vec![json!({"name":"Session dashboard","uri":URI,"mimeType":MIME})];
            resources.extend(BUNDLED.map(
                |(name, _)| json!({"name":name,"uri":skill_uri(name),"mimeType":"text/markdown"}),
            ));
            json!({"resources":resources})
        }
        "resources/read" if params["uri"] == URI => json!({"contents":[{
            "uri":URI,"mimeType":MIME,"text":include_str!("dashboard.html"),
            "_meta":{"ui":{"csp":{"connectDomains":[],"resourceDomains":[]}}}
        }]}),
        _ => {
            let Some((name, body)) = BUNDLED
                .into_iter()
                .find(|(name, _)| params["uri"] == skill_uri(name))
            else {
                let code = if protocol == Protocol::Modern {
                    -32602
                } else {
                    -32002
                };
                return error_response(id, code, "Resource not found", None);
            };
            if method == "skills/get" {
                json!({"skill":skill_entry((name, body))})
            } else {
                json!({"contents":[{"uri":params["uri"],"mimeType":"text/markdown","text":body}]})
            }
        }
    };
    protocol.response(id, value, true)
}
