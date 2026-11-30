//! Read ordinary Rust syntax; all ranges are UTF-8 byte offsets into stdin.
use std::io::{self, Read};

use proc_macro2::Span;
use serde_json::{json, Value};
use syn::parse::{Parse, ParseStream};
use syn::punctuated::Punctuated;
use syn::spanned::Spanned;
use syn::visit::{self, Visit};
use syn::{Expr, FnArg, Item, Lit, Macro, Pat, ReturnType, Stmt, Token};

fn range(span: Span) -> (usize, usize) {
    let bytes = span.byte_range();
    (bytes.start, bytes.end)
}

fn fragment(source: &str, span: Span) -> String {
    let (start, end) = range(span);
    source.get(start..end).unwrap_or("").to_owned()
}

fn location(span: Span) -> Value {
    let (start, end) = range(span);
    json!({"start": start, "end": end})
}

fn named_pattern(pattern: &Pat) -> Option<String> {
    match pattern {
        Pat::Ident(item) => Some(item.ident.to_string()),
        Pat::Type(item) => named_pattern(&item.pat),
        _ => None,
    }
}

fn expression_kind(expression: &Expr) -> &'static str {
    match expression {
        Expr::Lit(item) => match item.lit {
            Lit::Int(_) => "integer", Lit::Str(_) => "string", Lit::Bool(_) => "boolean",
            Lit::Char(_) => "character", Lit::Float(_) => "float", _ => "literal",
        },
        Expr::Path(_) => "path", Expr::Binary(_) => "binary", Expr::Unary(_) => "unary",
        Expr::Cast(_) => "cast", Expr::Call(_) => "call", Expr::MethodCall(_) => "method_call",
        Expr::Index(_) => "index", Expr::Paren(_) => "paren", Expr::Reference(_) => "reference",
        Expr::Range(_) => "range", Expr::Assign(_) => "assignment", Expr::Macro(_) => "macro",
        _ => "other",
    }
}

fn expression(source: &str, item: &Expr) -> Value {
    let (start, end) = range(item.span());
    let mut record = json!({"source": fragment(source, item.span()), "start": start,
                            "end": end, "kind": expression_kind(item)});
    match item {
        Expr::Lit(item) => if let Lit::Int(value) = &item.lit {
            record["integer_suffix"] = json!(value.suffix());
        },
        Expr::Cast(item) => {record["type"] = json!(fragment(source, item.ty.span()));},
        _ => {},
    }
    record
}

struct FormatInput {
    format: Expr,
    arguments: Punctuated<Expr, Token![,]>,
}

impl Parse for FormatInput {
    fn parse(input: ParseStream<'_>) -> syn::Result<Self> {
        let format = input.parse()?;
        let arguments = if input.is_empty() {
            Punctuated::new()
        } else {
            input.parse::<Token![,]>()?;
            Punctuated::parse_terminated(input)?
        };
        Ok(Self { format, arguments })
    }
}

struct FunctionVisitor<'a> {
    source: &'a str,
    prints: Vec<Value>,
    macros: Vec<Value>,
    calls: Vec<Value>,
    method_calls: Vec<Value>,
    locals: Vec<Value>,
    loops: Vec<Value>,
    returns: Vec<Value>,
    unsupported: Vec<Value>,
    print_argument_depth: usize,
}

impl<'a> FunctionVisitor<'a> {
    fn new(source: &'a str) -> Self {
        Self { source, prints: vec![], macros: vec![], calls: vec![], method_calls: vec![],
               locals: vec![], loops: vec![], returns: vec![], unsupported: vec![],
               print_argument_depth: 0 }
    }

    fn unsupported(&mut self, span: Span, reason: &str) {
        let mut entry = location(span);
        entry["reason"] = json!(reason);
        self.unsupported.push(entry);
    }

    fn record_macro(&mut self, item: &Macro, context: &str) {
        let path = item.path.segments.iter().map(|part| part.ident.to_string())
            .collect::<Vec<_>>().join("::");
        let name = item.path.segments.last().map(|part| part.ident.to_string()).unwrap_or_default();
        let (start, end) = range(item.span());
        let record = json!({"start": start, "end": end, "path": path,
                            "macro": name, "context": context,
                            "source": fragment(self.source, item.span())});
        self.macros.push(record.clone());
        if name != "print" && name != "println" {
            return;
        }
        let mut print = record;
        print["args"] = json!([]);
        print["in_print_argument"] = json!(self.print_argument_depth > 0);
        if self.print_argument_depth > 0 {
            self.unsupported(item.span(), "print argument contains a nested output operation");
        }
        if path != name && path != format!("std::{name}") {
            print["error"] = json!("print macro path is not the standard stdout macro");
        }
        match syn::parse2::<FormatInput>(item.tokens.clone()) {
            Ok(parsed) => {
                if let Expr::Lit(literal) = parsed.format {
                    if let Lit::Str(text) = literal.lit {
                        print["format"] = json!(text.value());
                    } else {
                        print["error"] = json!("printing requires a fixed string format literal");
                    }
                } else {
                    print["error"] = json!("printing requires a fixed string format literal");
                }
                let mut arguments = vec![];
                for argument in &parsed.arguments {
                    let (value, name) = match argument {
                        Expr::Assign(assignment) => match &*assignment.left {
                            Expr::Path(path) if path.path.is_ident(&fragment(self.source, path.span())) =>
                                (&*assignment.right, Some(fragment(self.source, path.span()))),
                            _ => (argument, None),
                        },
                        _ => (argument, None),
                    };
                    let mut details = expression(self.source, value);
                    details["name"] = json!(name);
                    arguments.push(details);
                    self.print_argument_depth += 1;
                    self.visit_expr(value);
                    self.print_argument_depth -= 1;
                }
                print["args"] = json!(arguments);
            },
            Err(error) => {
                // println!() is a valid special form with no format argument.
                if item.tokens.is_empty() && name == "println" {
                    print["format"] = json!("");
                } else {
                    print["error"] = json!(format!("invalid print arguments: {error}"));
                }
            },
        }
        if context != "statement" {
            self.unsupported(item.span(), "print macro is embedded in an expression");
        }
        self.prints.push(print);
    }
}

impl<'ast> Visit<'ast> for FunctionVisitor<'_> {
    fn visit_stmt(&mut self, item: &'ast Stmt) {
        if let Stmt::Macro(statement) = item {
            self.record_macro(&statement.mac, "statement");
        } else if let Stmt::Expr(Expr::Macro(statement), _) = item {
            self.record_macro(&statement.mac, "statement");
        } else {
            visit::visit_stmt(self, item);
        }
    }

    fn visit_expr_macro(&mut self, item: &'ast syn::ExprMacro) {
        self.record_macro(&item.mac, "expression");
    }

    fn visit_macro(&mut self, item: &'ast Macro) {
        self.record_macro(item, "other");
    }

    fn visit_item_fn(&mut self, item: &'ast syn::ItemFn) {
        self.unsupported(item.span(), "nested function definition has its own output context");
    }

    fn visit_item_macro(&mut self, item: &'ast syn::ItemMacro) {
        self.unsupported(item.span(), "local macro definitions require expansion before output analysis");
    }

    fn visit_expr_call(&mut self, item: &'ast syn::ExprCall) {
        let mut record = location(item.span());
        record["callee"] = json!(fragment(self.source, item.func.span()));
        record["args"] = json!(item.args.iter().map(|value| expression(self.source, value)).collect::<Vec<_>>());
        self.calls.push(record);
        visit::visit_expr_call(self, item);
    }

    fn visit_expr_method_call(&mut self, item: &'ast syn::ExprMethodCall) {
        let mut record = location(item.span());
        record["method"] = json!(item.method.to_string());
        record["receiver"] = json!(fragment(self.source, item.receiver.span()));
        record["args"] = json!(item.args.iter().map(|value| expression(self.source, value)).collect::<Vec<_>>());
        self.method_calls.push(record);
        visit::visit_expr_method_call(self, item);
    }

    fn visit_local(&mut self, item: &'ast syn::Local) {
        let mut record = location(item.span());
        record["name"] = json!(named_pattern(&item.pat));
        record["pattern"] = json!(fragment(self.source, item.pat.span()));
        record["type"] = match &item.pat {
            Pat::Type(pattern) => json!(fragment(self.source, pattern.ty.span())),
            _ => Value::Null,
        };
        record["initializer"] = item.init.as_ref().map(|value| expression(self.source, &value.expr)).unwrap_or(Value::Null);
        self.locals.push(record);
        visit::visit_local(self, item);
    }

    fn visit_expr_for_loop(&mut self, item: &'ast syn::ExprForLoop) {
        let mut record = location(item.span());
        record["kind"] = json!("for");
        record["pattern"] = json!(fragment(self.source, item.pat.span()));
        record["name"] = json!(named_pattern(&item.pat));
        record["iterator"] = expression(self.source, &item.expr);
        let (body_start, body_end) = range(item.body.span());
        record["body_start"] = json!(body_start);
        record["body_end"] = json!(body_end);
        self.loops.push(record);
        visit::visit_expr_for_loop(self, item);
    }

    fn visit_expr_return(&mut self, item: &'ast syn::ExprReturn) {
        let mut record = location(item.span());
        record["value"] = item.expr.as_ref().map(|value| expression(self.source, value)).unwrap_or(Value::Null);
        record["expression"] = item.expr.as_ref().map(|value| fragment(self.source, value.span())).map(Value::String).unwrap_or(Value::Null);
        self.returns.push(record);
        visit::visit_expr_return(self, item);
    }

    fn visit_expr_while(&mut self, item: &'ast syn::ExprWhile) {
        let mut record = location(item.span());
        let (body_start, body_end) = range(item.body.span());
        record["kind"] = json!("while");
        record["condition"] = expression(self.source, &item.cond);
        record["body_start"] = json!(body_start);
        record["body_end"] = json!(body_end);
        self.loops.push(record);
        visit::visit_expr_while(self, item);
    }

    fn visit_expr_loop(&mut self, item: &'ast syn::ExprLoop) {
        let mut record = location(item.span());
        let (body_start, body_end) = range(item.body.span());
        record["kind"] = json!("loop");
        record["body_start"] = json!(body_start);
        record["body_end"] = json!(body_end);
        self.loops.push(record);
        visit::visit_expr_loop(self, item);
    }

    fn visit_expr_try(&mut self, item: &'ast syn::ExprTry) {
        self.unsupported(item.span(), "the ? operator can leave the output context early");
        visit::visit_expr_try(self, item);
    }

    fn visit_expr_closure(&mut self, item: &'ast syn::ExprClosure) {
        self.unsupported(item.span(), "closure output needs a separate output context");
        visit::visit_expr_closure(self, item);
    }
}

fn analyze(source: &str) -> syn::Result<Value> {
    let parsed = syn::parse_file(source)?;
    let mut functions = vec![];
    let mut items = vec![];
    for item in &parsed.items {
        let kind = match item {
            Item::Fn(_) => "function", Item::Use(_) => "use", Item::Macro(_) => "macro",
            Item::Mod(_) => "module", Item::Impl(_) => "impl", Item::Trait(_) => "trait",
            Item::Struct(_) => "struct", Item::Enum(_) => "enum", Item::Const(_) => "const",
            Item::Static(_) => "static", Item::Type(_) => "type", _ => "other",
        };
        let mut record = location(item.span());
        record["kind"] = json!(kind);
        record["source"] = json!(fragment(source, item.span()));
        items.push(record);
        let Item::Fn(function) = item else { continue; };
        let mut visitor = FunctionVisitor::new(source);
        visitor.visit_block(&function.block);
        let (start, end) = range(function.span());
        let (body_start, body_end) = range(function.block.span());
        let params = function.sig.inputs.iter().map(|input| match input {
            FnArg::Typed(input) => json!({"name": named_pattern(&input.pat),
                "pattern": fragment(source, input.pat.span()), "type": fragment(source, input.ty.span())}),
            FnArg::Receiver(_) => json!({"name": "self", "pattern": "self", "type": null}),
        }).collect::<Vec<_>>();
        let return_type = match &function.sig.output {
            ReturnType::Default => "()".to_owned(),
            ReturnType::Type(_, item) => fragment(source, item.span()),
        };
        functions.push(json!({
            "name": function.sig.ident.to_string(), "start": start, "end": end,
            "signature": fragment(source, function.sig.span()),
            "body_start": body_start, "body_end": body_end, "params": params,
            "return_type": return_type, "prints": visitor.prints, "macros": visitor.macros,
            "calls": visitor.calls, "method_calls": visitor.method_calls,
            "locals": visitor.locals, "loops": visitor.loops, "returns": visitor.returns,
            "unsupported": visitor.unsupported,
        }));
    }
    Ok(json!({"offset_unit": "utf8_bytes", "functions": functions, "items": items,
              "has_main": parsed.items.iter().any(|item| matches!(item, Item::Fn(f) if f.sig.ident == "main"))}))
}

fn main() {
    let mut source = String::new();
    if let Err(error) = io::stdin().read_to_string(&mut source) {
        eprintln!("cannot read Rust source: {error}");
        std::process::exit(2);
    }
    match analyze(&source) {
        Ok(result) => println!("{result}"),
        Err(error) => {
            let span = error.span();
            println!("{}", json!({"error": error.to_string(), "location": location(span)}));
            std::process::exit(1);
        },
    }
}
