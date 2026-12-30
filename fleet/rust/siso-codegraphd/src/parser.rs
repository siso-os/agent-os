//! Source text -> symbols, call edges and imports, from the tree-sitter syntax tree.
//!
//! The walk keeps its own stack: a minified expression can nest thousands of levels deep, and recursion would overflow the
//! thread stack and take the process down.

use std::cell::RefCell;
use std::collections::{HashMap, HashSet};

use tree_sitter::{Language, Node, Parser, TreeCursor};

use crate::filters::Lang;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SymbolKind {
    Function = 0,
    Method = 1,
    Class = 2,
    Interface = 3,
    Type = 4,
    Enum = 5,
    Const = 6,
    Struct = 7,
    Trait = 8,
    Macro = 9,
    Module = 10,
}

impl SymbolKind {
    pub const ALL: [SymbolKind; 11] = [
        SymbolKind::Function,
        SymbolKind::Method,
        SymbolKind::Class,
        SymbolKind::Interface,
        SymbolKind::Type,
        SymbolKind::Enum,
        SymbolKind::Const,
        SymbolKind::Struct,
        SymbolKind::Trait,
        SymbolKind::Macro,
        SymbolKind::Module,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            SymbolKind::Function => "function",
            SymbolKind::Method => "method",
            SymbolKind::Class => "class",
            SymbolKind::Interface => "interface",
            SymbolKind::Type => "type",
            SymbolKind::Enum => "enum",
            SymbolKind::Const => "const",
            SymbolKind::Struct => "struct",
            SymbolKind::Trait => "trait",
            SymbolKind::Macro => "macro",
            SymbolKind::Module => "mod",
        }
    }

    pub fn from_id(id: i64) -> &'static str {
        Self::ALL.get(id as usize).map_or("symbol", |k| k.as_str())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum EdgeKind {
    Call = 0,
    /// The name is listed in an import statement.
    Import = 1,
    /// A known name handed on without being called: `list.map(render)`, `@cached`, `extends Base`.
    Ref = 2,
}

impl EdgeKind {
    pub fn from_id(id: i64) -> &'static str {
        match id {
            0 => "call",
            1 => "import",
            _ => "ref",
        }
    }
}

#[derive(Debug, Clone)]
pub struct Symbol {
    pub name: String,
    /// Qualified name of the enclosing class or function, "" at the top level.
    pub parent: String,
    pub kind: SymbolKind,
    pub exported: bool,
    pub start_line: u32,
    pub end_line: u32,
    pub signature: String,
    pub doc: String,
}

impl Symbol {
    pub fn qname(&self) -> String {
        join_name(&self.parent, &self.name)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Edge {
    /// Index into `ParsedFile::symbols` of the enclosing symbol.
    pub caller: Option<usize>,
    pub name: String,
    /// The word before the dot: `this`, `self`, a class or module name, or "".
    pub recv: String,
    pub line: u32,
    pub kind: EdgeKind,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Import {
    pub module: String,
    pub line: u32,
}

#[derive(Debug, Default)]
pub struct ParsedFile {
    pub symbols: Vec<Symbol>,
    pub edges: Vec<Edge>,
    pub imports: Vec<Import>,
}

pub fn join_name(parent: &str, name: &str) -> String {
    if parent.is_empty() {
        name.to_string()
    } else {
        format!("{parent}.{name}")
    }
}

thread_local! {
    static PARSER: RefCell<Parser> = RefCell::new(Parser::new());
}

fn language_for(lang: Lang) -> Language {
    match lang {
        Lang::Shell => unreachable!("shell::parse reads scripts without a grammar"),
        Lang::TypeScript => tree_sitter_typescript::LANGUAGE_TYPESCRIPT.into(),
        Lang::Tsx => tree_sitter_typescript::LANGUAGE_TSX.into(),
        Lang::JavaScript => tree_sitter_javascript::LANGUAGE.into(),
        Lang::Python => tree_sitter_python::LANGUAGE.into(),
        Lang::Rust => tree_sitter_rust::LANGUAGE.into(),
    }
}

pub fn parse_file(lang: Lang, source: &str) -> ParsedFile {
    if lang == Lang::Shell {
        return crate::shell::parse(source);
    }
    let tree = PARSER.with(|cell| {
        let mut parser = cell.borrow_mut();
        parser.set_language(&language_for(lang)).expect("grammar matches the linked tree-sitter");
        parser.parse(source, None)
    });
    let Some(tree) = tree else {
        return ParsedFile::default();
    };
    let mut walk = Walk {
        lang,
        source,
        lines: source.lines().collect(),
        out: ParsedFile::default(),
        scope: Vec::new(),
        exported_range: 0..0,
        exported_names: HashSet::new(),
        aliases: HashMap::new(),
        refs: Vec::new(),
        todo: Vec::new(),
    };
    let mut cursor = tree.walk();
    walk.todo.push(Step::Visit(tree.root_node()));
    while let Some(step) = walk.todo.pop() {
        match step {
            Step::Visit(node) => walk.visit(node, &mut cursor),
            Step::Leave => {
                walk.scope.pop();
            }
        }
    }
    walk.finish()
}

enum Step<'t> {
    Visit(Node<'t>),
    Leave,
}

struct Scope {
    /// None for a Rust `impl` block: it names its methods but is not a symbol itself.
    symbol: Option<usize>,
    qname: String,
    is_class: bool,
    exported: bool,
}

struct Walk<'a, 't> {
    lang: Lang,
    source: &'a str,
    lines: Vec<&'a str>,
    out: ParsedFile,
    scope: Vec<Scope>,
    exported_range: std::ops::Range<usize>,
    exported_names: HashSet<String>,
    /// `import { a as b }`: b -> a, so a call to b counts as a call to a.
    aliases: HashMap<String, String>,
    refs: Vec<Edge>,
    todo: Vec<Step<'t>>,
}

fn line_of(node: Node<'_>) -> u32 {
    node.start_position().row as u32 + 1
}

impl<'a, 't> Walk<'a, 't> {
    fn text(&self, node: Node<'_>) -> &'a str {
        self.source.get(node.byte_range()).unwrap_or("")
    }

    fn field_text(&self, node: Node<'_>, field: &str) -> Option<&'a str> {
        node.child_by_field_name(field).map(|n| self.text(n))
    }

    fn caller(&self) -> Option<usize> {
        self.scope.iter().rev().find_map(|s| s.symbol)
    }

    fn visit(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) {
        let descend = match self.lang {
            Lang::TypeScript | Lang::Tsx | Lang::JavaScript => self.visit_js(node, cursor),
            Lang::Python => self.visit_python(node, cursor),
            Lang::Rust => self.visit_rust(node, cursor),
            Lang::Shell => false,
        };
        if descend && node.child_count() > 0 {
            let at = self.todo.len();
            self.todo.extend(node.children(cursor).map(Step::Visit));
            self.todo[at..].reverse();
        }
    }

    /// Record a symbol. `whole` is the node whose lines it spans, `body` where its signature ends.
    fn symbol(&mut self, whole: Node<'t>, name: &str, kind: SymbolKind, body: Option<Node<'t>>, exported: bool) -> usize {
        let start = whole.start_byte();
        let sig_end = body.map_or(whole.end_byte(), |b| b.start_byte()).max(start);
        let start_line = line_of(whole);
        self.out.symbols.push(Symbol {
            name: name.to_string(),
            parent: self.scope.last().map(|s| s.qname.clone()).unwrap_or_default(),
            kind,
            exported,
            start_line,
            end_line: whole.end_position().row as u32 + 1,
            signature: squeeze(self.source.get(start..sig_end).unwrap_or(""), 160),
            doc: self.comment_above(start_line),
        });
        self.out.symbols.len() - 1
    }

    /// Everything visited until the matching `Leave` belongs to this symbol.
    fn enter(&mut self, symbol: Option<usize>, name: &str, is_class: bool, exported: bool) {
        let qname = join_name(self.scope.last().map_or("", |s| s.qname.as_str()), name);
        self.scope.push(Scope { symbol, qname, is_class, exported });
        self.todo.push(Step::Leave);
    }

    fn edge(&mut self, node: Node<'_>, name: &str, recv: &str, kind: EdgeKind) {
        if name.is_empty() || name.len() > 200 {
            return;
        }
        let edge = Edge {
            caller: self.caller(),
            name: name.to_string(),
            recv: if recv.len() > 100 { String::new() } else { recv.to_string() },
            line: line_of(node),
            kind,
        };
        if kind == EdgeKind::Ref {
            self.refs.push(edge);
        } else {
            self.out.edges.push(edge);
        }
    }

    fn import(&mut self, module: &str, line: u32) {
        if !module.is_empty() && module.len() <= 300 && !module.contains(['\n', '\0']) {
            self.out.imports.push(Import { module: module.to_string(), line });
        }
    }

    /// First line of the comment directly above a symbol, past decorators and attributes.
    fn comment_above(&self, start_line: u32) -> String {
        let mut i = start_line as usize - 1;
        let line = |i: usize| self.lines.get(i).map_or("", |l| l.trim());
        while i > 0 && (line(i - 1).starts_with('@') || line(i - 1).starts_with("#[")) {
            i -= 1;
        }
        let end = i;
        if i > 0 && line(i - 1).ends_with("*/") {
            while i > 0 && end - i < 60 {
                i -= 1;
                if line(i).starts_with("/*") {
                    break;
                }
            }
        } else {
            let mark = if self.lang == Lang::Python { "#" } else { "//" };
            while i > 0 && end - i < 60 && line(i - 1).starts_with(mark) {
                i -= 1;
            }
        }
        (i..end)
            .map(|n| line(n).trim_matches(|c: char| matches!(c, '/' | '*' | '#' | '!') || c.is_whitespace()))
            .find(|t| !t.is_empty() && !t.starts_with('@'))
            .map(|t| squeeze(t, 200))
            .unwrap_or_default()
    }

    fn finish(mut self) -> ParsedFile {
        for s in &mut self.out.symbols {
            if s.parent.is_empty() && self.exported_names.contains(&s.name) {
                s.exported = true;
            }
        }
        // A bare name passed around is only worth an edge when this file defines or imports it; the rest are locals.
        let mut known: HashSet<&str> = self.out.symbols.iter().map(|s| s.name.as_str()).collect();
        known.extend(self.out.edges.iter().filter(|e| e.kind == EdgeKind::Import).map(|e| e.name.as_str()));
        known.extend(self.aliases.keys().map(String::as_str));
        // Nor is the name in its own declaration.
        let declared: HashSet<(&str, u32)> = self.out.symbols.iter().map(|s| (s.name.as_str(), s.start_line)).collect();
        let own = |e: &Edge| {
            declared.contains(&(e.name.as_str(), e.line)) || e.caller.is_some_and(|c| self.out.symbols[c].name == e.name)
        };
        let refs: Vec<Edge> =
            std::mem::take(&mut self.refs).into_iter().filter(|e| known.contains(e.name.as_str()) && !own(e)).collect();
        self.out.edges.extend(refs);
        for e in &mut self.out.edges {
            if e.recv.is_empty() && e.kind != EdgeKind::Import {
                if let Some(original) = self.aliases.get(&e.name) {
                    e.name.clone_from(original);
                }
            }
        }
        let mut seen = HashSet::new();
        self.out.edges.retain(|e| seen.insert(e.clone()));
        let mut seen = HashSet::new();
        self.out.imports.retain(|i| seen.insert(i.clone()));
        self.out
    }

    // --- TypeScript and JavaScript ---------------------------------------------------------------------------------

    fn js_exported(&self, node: Node<'_>) -> bool {
        match self.scope.last() {
            Some(s) => s.is_class && s.exported,
            None => self.exported_range.contains(&node.start_byte()),
        }
    }

    fn js_function(&mut self, whole: Node<'t>, name: &str, kind: SymbolKind, function: Node<'t>) {
        let exported = self.js_exported(whole);
        let id = self.symbol(whole, name, kind, function.child_by_field_name("body"), exported);
        self.enter(Some(id), name, false, false);
    }

    fn visit_js(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) -> bool {
        match node.kind() {
            "function_declaration" | "generator_function_declaration" | "function_signature" => {
                if let Some(name) = self.field_text(node, "name") {
                    self.js_function(node, name, SymbolKind::Function, node);
                }
            }
            "class_declaration" | "abstract_class_declaration" => {
                if let Some(name) = self.field_text(node, "name") {
                    let exported = self.js_exported(node);
                    let id = self.symbol(node, name, SymbolKind::Class, node.child_by_field_name("body"), exported);
                    self.enter(Some(id), name, true, exported);
                }
            }
            "method_definition" => {
                if let Some(name) = self.field_text(node, "name") {
                    self.js_function(node, strip_quotes(name), SymbolKind::Method, node);
                }
            }
            // class field: `save = async () => {...}`
            "public_field_definition" | "field_definition" => {
                let name = self.field_text(node, "name").or_else(|| self.field_text(node, "property"));
                let value = node.child_by_field_name("value").filter(|v| is_js_function(*v));
                if let (Some(name), Some(value)) = (name, value) {
                    self.js_function(node, name, SymbolKind::Method, value);
                }
            }
            "interface_declaration" => self.js_type(node, SymbolKind::Interface),
            "type_alias_declaration" => self.js_type(node, SymbolKind::Type),
            "enum_declaration" => self.js_type(node, SymbolKind::Enum),
            "variable_declarator" => self.js_variable(node),
            "import_statement" => {
                self.js_import(node, cursor);
                return false;
            }
            "export_statement" => self.js_export(node, cursor),
            "call_expression" => {
                if let Some(function) = node.child_by_field_name("function") {
                    let (recv, name) = self.js_callee(function);
                    if name == "import" || (name == "require" && recv.is_empty()) {
                        let first = node.child_by_field_name("arguments").and_then(|a| a.named_child(0));
                        if let Some(arg) = first.filter(|a| matches!(a.kind(), "string" | "template_string")) {
                            self.import(strip_quotes(self.text(arg)), line_of(node));
                        }
                    } else {
                        self.edge(name_node(function), name, recv, EdgeKind::Call);
                    }
                }
            }
            "new_expression" => {
                if let Some(ctor) = node.child_by_field_name("constructor") {
                    let (recv, name) = self.js_callee(ctor);
                    self.edge(name_node(ctor), name, recv, EdgeKind::Call);
                }
            }
            "jsx_opening_element" | "jsx_self_closing_element" => {
                if let Some(tag) = node.child_by_field_name("name") {
                    let text = self.text(tag);
                    let (recv, name) = text.rsplit_once('.').unwrap_or(("", text));
                    if name.starts_with(|c: char| c.is_ascii_uppercase()) {
                        self.edge(tag, name, last_word(recv), EdgeKind::Call);
                    }
                }
            }
            "arguments" | "jsx_expression" | "array" | "extends_clause" | "class_heritage" | "decorator" => {
                self.bare_names(node, cursor, "identifier");
            }
            "shorthand_property_identifier" => self.edge(node, self.text(node), "", EdgeKind::Ref),
            "pair" | "assignment_expression" => {
                let value = node.child_by_field_name("value").or_else(|| node.child_by_field_name("right"));
                if let Some(value) = value.filter(|v| v.kind() == "identifier") {
                    self.edge(value, self.text(value), "", EdgeKind::Ref);
                }
            }
            "type_identifier" => self.edge(node, self.text(node), "", EdgeKind::Ref),
            _ => {}
        }
        true
    }

    fn js_type(&mut self, node: Node<'t>, kind: SymbolKind) {
        if let Some(name) = self.field_text(node, "name") {
            let body = node.child_by_field_name("body").or_else(|| node.child_by_field_name("value"));
            let exported = self.js_exported(node);
            self.symbol(node, name, kind, body, exported);
        }
    }

    fn js_variable(&mut self, node: Node<'t>) {
        let (Some(name), Some(value)) = (node.child_by_field_name("name"), node.child_by_field_name("value")) else {
            return;
        };
        if name.kind() != "identifier" {
            return;
        }
        let text = self.text(name);
        if is_js_function(value) {
            self.js_function(node, text, SymbolKind::Function, value);
            return;
        }
        if value.kind() == "call_expression" {
            // const Row = memo(function Row() {...}), const save = useCallback(() => {...})
            let (_, wrapper) = value.child_by_field_name("function").map_or(("", ""), |f| self.js_callee(f));
            let inner = value.child_by_field_name("arguments").and_then(|a| a.named_child(0));
            if let (true, Some(inner)) = (matches!(wrapper, "memo" | "forwardRef" | "useCallback" | "cache"), inner) {
                if is_js_function(inner) {
                    self.js_function(node, text, SymbolKind::Function, inner);
                    return;
                }
            }
        }
        if self.scope.is_empty() && self.exported_range.contains(&node.start_byte()) {
            let id = self.symbol(node, text, SymbolKind::Const, Some(value), true);
            self.enter(Some(id), text, false, false);
        } else if value.kind() == "identifier" {
            self.edge(value, self.text(value), "", EdgeKind::Ref);
        }
    }

    fn js_import(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) {
        let line = line_of(node);
        if let Some(source) = node.child_by_field_name("source") {
            self.import(strip_quotes(self.text(source)), line);
        }
        let mut todo: Vec<Node<'t>> = node.children(cursor).collect();
        while let Some(n) = todo.pop() {
            match n.kind() {
                "import_specifier" => {
                    let name = self.field_text(n, "name").unwrap_or("");
                    self.edge(n, name, "", EdgeKind::Import);
                    if let Some(alias) = self.field_text(n, "alias") {
                        self.aliases.insert(alias.to_string(), name.to_string());
                    }
                }
                "import_clause" => {
                    let children: Vec<Node<'t>> = n.children(cursor).collect();
                    for c in children {
                        if c.kind() == "identifier" {
                            self.edge(c, self.text(c), "", EdgeKind::Import);
                        } else {
                            todo.push(c);
                        }
                    }
                }
                "import_require_clause" => {
                    if let Some(source) = n.child_by_field_name("source") {
                        self.import(strip_quotes(self.text(source)), line);
                    }
                }
                "named_imports" => todo.extend(n.children(cursor)),
                _ => {}
            }
        }
    }

    fn js_export(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) {
        let source = node.child_by_field_name("source");
        if let Some(source) = source {
            self.import(strip_quotes(self.text(source)), line_of(node));
        }
        if self.scope.is_empty() {
            self.exported_range = node.byte_range();
        }
        let children: Vec<Node<'t>> = node.children(cursor).collect();
        for c in children {
            if c.kind() == "identifier" {
                self.exported_names.insert(self.text(c).to_string());
            } else if c.kind() == "export_clause" {
                let specs: Vec<Node<'t>> = c.named_children(cursor).collect();
                for spec in specs {
                    let name = self.field_text(spec, "name").unwrap_or("");
                    if source.is_some() {
                        self.edge(spec, name, "", EdgeKind::Import);
                    } else {
                        self.exported_names.insert(name.to_string());
                    }
                }
            }
        }
    }

    /// (word before the dot, called name) of a call target.
    fn js_callee(&self, node: Node<'_>) -> (&'a str, &'a str) {
        match node.kind() {
            "identifier" | "import" => ("", self.text(node)),
            "member_expression" => {
                let name = self.field_text(node, "property").unwrap_or("");
                (node.child_by_field_name("object").map_or("", |o| self.receiver(o)), name)
            }
            "non_null_expression" | "parenthesized_expression" | "instantiation_expression" => {
                node.named_child(0).map_or(("", ""), |inner| self.js_callee(inner))
            }
            _ => ("", ""),
        }
    }

    /// `this.desk.open()` -> "desk"; anything longer than a name chain -> "?" (some value we cannot name).
    fn receiver(&self, node: Node<'_>) -> &'a str {
        let text = self.text(node);
        if text.len() <= 100 && text.chars().all(|c| c.is_alphanumeric() || matches!(c, '_' | '$' | '.' | '#' | ':' | '?' | '!'))
        {
            last_word(text)
        } else {
            "?"
        }
    }

    fn bare_names(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>, kind: &str) {
        let names: Vec<Node<'t>> = node.children(cursor).filter(|c| c.kind() == kind).collect();
        for n in names {
            self.edge(n, self.text(n), "", EdgeKind::Ref);
        }
    }

    // --- Python ----------------------------------------------------------------------------------------------------

    fn visit_python(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) -> bool {
        match node.kind() {
            "class_definition" | "function_definition" => {
                if let Some(name) = self.field_text(node, "name") {
                    let is_class = node.kind() == "class_definition";
                    let kind = match self.scope.last() {
                        _ if is_class => SymbolKind::Class,
                        Some(s) if s.is_class => SymbolKind::Method,
                        _ => SymbolKind::Function,
                    };
                    let exported = !name.starts_with('_') && self.scope.last().is_none_or(|s| s.is_class && s.exported);
                    let body = node.child_by_field_name("body");
                    let id = self.symbol(node, name, kind, body, exported);
                    let first = body.and_then(|b| b.named_child(0)).filter(|n| n.kind() == "expression_statement");
                    if let Some(doc) = first.and_then(|n| n.named_child(0)).filter(|n| n.kind() == "string") {
                        let text = self.text(doc).trim_start_matches(['r', 'b', 'u', 'f', 'R']);
                        let line = strip_quotes(text).lines().map(str::trim).find(|l| !l.is_empty());
                        self.out.symbols[id].doc = squeeze(line.unwrap_or(""), 200);
                    }
                    self.enter(Some(id), name, is_class, exported);
                }
            }
            "import_statement" => {
                let children: Vec<Node<'t>> = node.named_children(cursor).collect();
                for c in children {
                    let target = if c.kind() == "aliased_import" { self.field_text(c, "name") } else { Some(self.text(c)) };
                    self.import(target.unwrap_or(""), line_of(node));
                }
                return false;
            }
            "import_from_statement" => {
                let module = self.field_text(node, "module_name").unwrap_or("").replace(char::is_whitespace, "");
                self.import(&module, line_of(node));
                let sep = if module.is_empty() || module.ends_with('.') { "" } else { "." };
                let children: Vec<Node<'t>> = node.children_by_field_name("name", cursor).collect();
                for c in children {
                    let aliased = c.kind() == "aliased_import";
                    let name = if aliased { self.field_text(c, "name").unwrap_or("") } else { self.text(c) };
                    self.edge(c, name, "", EdgeKind::Import);
                    // `from pkg import mod` may name a submodule
                    self.import(&format!("{module}{sep}{name}"), line_of(node));
                    if let Some(alias) = self.field_text(c, "alias").filter(|_| aliased) {
                        self.aliases.insert(alias.to_string(), name.to_string());
                    }
                }
                return false;
            }
            "call" => {
                if let Some(function) = node.child_by_field_name("function") {
                    match function.kind() {
                        "identifier" => self.edge(function, self.text(function), "", EdgeKind::Call),
                        "attribute" => {
                            let name = self.field_text(function, "attribute").unwrap_or("");
                            let recv = function.child_by_field_name("object").map_or("", |o| self.receiver(o));
                            self.edge(name_node(function), name, recv, EdgeKind::Call);
                        }
                        _ => {}
                    }
                }
            }
            "argument_list" | "decorator" | "list" | "tuple" | "return_statement" => {
                self.bare_names(node, cursor, "identifier");
            }
            "keyword_argument" | "pair" => {
                if let Some(value) = node.child_by_field_name("value").filter(|v| v.kind() == "identifier") {
                    self.edge(value, self.text(value), "", EdgeKind::Ref);
                }
            }
            "assignment" if self.scope.is_empty() => {
                let left = node.child_by_field_name("left").filter(|l| l.kind() == "identifier");
                if let Some(name) = left.map(|l| self.text(l)).filter(|n| is_constant_name(n)) {
                    self.symbol(node, name, SymbolKind::Const, node.child_by_field_name("right"), true);
                }
            }
            _ => {}
        }
        true
    }

    // --- Rust ------------------------------------------------------------------------------------------------------

    fn visit_rust(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) -> bool {
        let kind = match node.kind() {
            "struct_item" | "union_item" => SymbolKind::Struct,
            "enum_item" => SymbolKind::Enum,
            "type_item" => SymbolKind::Type,
            "trait_item" => SymbolKind::Trait,
            "const_item" | "static_item" => SymbolKind::Const,
            "macro_definition" => SymbolKind::Macro,
            "function_item" | "function_signature_item" => match self.scope.last() {
                Some(s) if s.is_class => SymbolKind::Method,
                _ => SymbolKind::Function,
            },
            "mod_item" => {
                let name = self.field_text(node, "name").unwrap_or("");
                if node.child_by_field_name("body").is_none() {
                    self.import(&format!("mod::{name}"), line_of(node));
                    return false;
                }
                SymbolKind::Module
            }
            "impl_item" => {
                let ty = self.field_text(node, "type").unwrap_or("");
                let base = ty.split('<').next().unwrap_or(ty).rsplit("::").next().unwrap_or(ty);
                let name = base.trim_start_matches(['&', '\'']).trim();
                self.enter(None, name, true, false);
                return true;
            }
            _ => return self.visit_rust_use(node, cursor),
        };
        let Some(name) = self.field_text(node, "name") else {
            return true;
        };
        let exported = node.child(0).is_some_and(|c| c.kind() == "visibility_modifier");
        let body = match kind {
            SymbolKind::Const => node.child_by_field_name("value"),
            SymbolKind::Macro => node.child_by_field_name("name").and_then(|n| n.next_sibling()),
            _ => node.child_by_field_name("body"),
        };
        let id = self.symbol(node, name, kind, body, exported);
        match kind {
            SymbolKind::Function | SymbolKind::Method => self.enter(Some(id), name, false, false),
            SymbolKind::Trait => self.enter(Some(id), name, true, exported),
            SymbolKind::Macro => return false,
            _ => {}
        }
        true
    }

    fn visit_rust_use(&mut self, node: Node<'t>, cursor: &mut TreeCursor<'t>) -> bool {
        match node.kind() {
            "use_declaration" => {
                if let Some(arg) = node.child_by_field_name("argument") {
                    self.rust_use(arg, cursor);
                }
                return false;
            }
            "call_expression" => {
                let function = node.child_by_field_name("function");
                let function = match function {
                    Some(f) if f.kind() == "generic_function" => f.child_by_field_name("function"),
                    f => f,
                };
                if let Some(f) = function {
                    match f.kind() {
                        "identifier" => self.edge(f, self.text(f), "", EdgeKind::Call),
                        "field_expression" => {
                            let recv = f.child_by_field_name("value").map_or("", |v| self.receiver(v));
                            self.edge(name_node(f), self.field_text(f, "field").unwrap_or(""), recv, EdgeKind::Call);
                        }
                        "scoped_identifier" => {
                            let recv = f.child_by_field_name("path").map_or("", |p| self.receiver(p));
                            self.edge(name_node(f), self.field_text(f, "name").unwrap_or(""), recv, EdgeKind::Call);
                        }
                        _ => {}
                    }
                }
            }
            // `crate::db::open()` written out in full reaches that module without a `use`
            "scoped_identifier" | "scoped_type_identifier" => {
                let text = self.text(node);
                if ["crate::", "super::", "self::"].iter().any(|p| text.starts_with(p)) && !text.contains(['<', ' ', '\n']) {
                    self.import(up_to_type(text), line_of(node));
                    return false;
                }
            }
            "macro_invocation" => {
                let name = self.field_text(node, "macro").unwrap_or("");
                self.edge(node, last_word(name), "", EdgeKind::Call);
            }
            // The arguments of a macro are plain tokens: a name followed by "(" is a call.
            "token_tree" => {
                let tokens: Vec<Node<'t>> = node.children(cursor).collect();
                for (i, t) in tokens.iter().enumerate() {
                    let next = tokens.get(i + 1);
                    if t.kind() == "identifier" && next.is_some_and(|n| self.text(*n).starts_with('(')) {
                        self.edge(*t, self.text(*t), "", EdgeKind::Call);
                    }
                }
            }
            "arguments" | "array_expression" => self.bare_names(node, cursor, "identifier"),
            "field_initializer" => {
                if let Some(value) = node.child_by_field_name("value").filter(|v| v.kind() == "identifier") {
                    self.edge(value, self.text(value), "", EdgeKind::Ref);
                }
            }
            "type_identifier" => self.edge(node, self.text(node), "", EdgeKind::Ref),
            _ => {}
        }
        true
    }

    /// `use a::{b::C, d as e, f::*}` -> a::b::C, a::d, a::f
    fn rust_use(&mut self, argument: Node<'t>, cursor: &mut TreeCursor<'t>) {
        let mut todo = vec![(argument, String::new())];
        while let Some((node, prefix)) = todo.pop() {
            let join = |path: &str| match (prefix.is_empty(), path.is_empty()) {
                (true, _) => path.to_string(),
                (_, true) => prefix.clone(),
                _ => format!("{prefix}::{path}"),
            };
            match node.kind() {
                "use_list" => todo.extend(node.named_children(cursor).map(|c| (c, prefix.clone()))),
                "scoped_use_list" => {
                    let path = join(self.field_text(node, "path").unwrap_or(""));
                    if let Some(list) = node.child_by_field_name("list") {
                        todo.push((list, path));
                    }
                }
                "use_wildcard" => {
                    let path = node.named_child(0).map_or("", |n| self.text(n));
                    self.import(&join(path), line_of(node));
                }
                "use_as_clause" => {
                    let path = join(self.field_text(node, "path").unwrap_or(""));
                    let name = last_word(&path).to_string();
                    self.edge(node, &name, "", EdgeKind::Import);
                    self.import(up_to_type(&path), line_of(node));
                    if let Some(alias) = self.field_text(node, "alias") {
                        self.aliases.insert(alias.to_string(), name);
                    }
                }
                "self" => self.import(&prefix, line_of(node)),
                "identifier" | "scoped_identifier" | "crate" | "super" => {
                    let path = join(self.text(node));
                    self.edge(node, last_word(&path), "", EdgeKind::Import);
                    self.import(up_to_type(&path), line_of(node));
                }
                _ => {}
            }
        }
    }
}

/// The node that holds the called name, for its line: in `a\n  .b()` the call to b is on line 2.
fn name_node(callee: Node<'_>) -> Node<'_> {
    ["property", "attribute", "field", "name"].iter().find_map(|f| callee.child_by_field_name(f)).unwrap_or(callee)
}

fn is_js_function(node: Node<'_>) -> bool {
    matches!(node.kind(), "arrow_function" | "function_expression" | "generator_function")
}

fn is_constant_name(name: &str) -> bool {
    name.len() > 1
        && name.starts_with(|c: char| c.is_ascii_uppercase())
        && name.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
}

fn last_word(chain: &str) -> &str {
    chain.trim_end_matches(['?', '!']).rsplit(['.', ':']).next().unwrap_or(chain).trim_matches(['?', '!'])
}

/// `crate::db::Row::new` -> `crate::db::Row`: past a type, a path no longer names modules.
fn up_to_type(path: &str) -> &str {
    let mut end = 0;
    for part in path.split("::") {
        end += part.len();
        if part.starts_with(|c: char| c.is_ascii_uppercase()) {
            return &path[..end];
        }
        end += 2;
    }
    path
}

fn strip_quotes(s: &str) -> &str {
    s.trim().trim_matches(['"', '\'', '`'])
}

/// One line, single spaces, no opening bracket or `=>` left over from the body, at most `max` characters.
fn squeeze(raw: &str, max: usize) -> String {
    let mut out = String::with_capacity(raw.len().min(max));
    let mut count = 0;
    'words: for word in raw.split_whitespace() {
        if !out.is_empty() {
            out.push(' ');
            count += 1;
        }
        for c in word.chars() {
            if count >= max {
                break 'words;
            }
            out.push(c);
            count += 1;
        }
    }
    loop {
        let cut = out.trim_end_matches(['{', ':', '=', ' ']).len();
        let cut = out[..cut].strip_suffix("=>").map_or(cut, str::len);
        if cut == out.len() {
            return out;
        }
        out.truncate(cut);
    }
}

/// "parseHTTPRequest_v2" -> "parse http request v2", so a search for a word meets it inside an identifier.
pub fn identifier_words(name: &str) -> String {
    let mut words: Vec<String> = Vec::new();
    for chunk in name.split(|c: char| !c.is_alphanumeric()).filter(|c| !c.is_empty()) {
        let chars: Vec<char> = chunk.chars().collect();
        let mut start = 0;
        for i in 1..chars.len() {
            let (prev, cur) = (chars[i - 1], chars[i]);
            let next_is_lower = chars.get(i + 1).is_some_and(|n| n.is_lowercase());
            if (!prev.is_uppercase() && cur.is_uppercase())
                || (prev.is_ascii_digit() && cur.is_alphabetic())
                || (prev.is_uppercase() && cur.is_uppercase() && next_is_lower)
            {
                words.push(chars[start..i].iter().collect::<String>().to_lowercase());
                start = i;
            }
        }
        words.push(chars[start..].iter().collect::<String>().to_lowercase());
    }
    words.join(" ")
}
