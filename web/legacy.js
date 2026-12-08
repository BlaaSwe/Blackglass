// Translate the original hourly Target Lab expression grammar into editable native nodes.
(function () {
  "use strict";

  const operations = new Map([
    ["+", "add"],
    ["-", "sub"],
    ["*", "mul"],
    ["/", "div"],
  ]);
  const readers = new Set(["p", "avg", "min", "max", "tri", "gauss"]);
  const maxOffset = 1441;

  function integer(value, name, low, high) {
    if (!Number.isInteger(value) || value < low || value > high) {
      throw Error(`${name} must be a whole number between ${low} and ${high}.`);
    }
    return value;
  }

  function parse(target) {
    const h = integer(target.horizon, "Horizon", 1, 720);
    const r = integer(target.radius, "Radius", 0, 720);
    const expr = target.expr;
    if (typeof expr !== "string" || !expr.trim() || expr.length > 500)
      throw Error("Use a formula of 1–500 characters.");
    const pattern = /\s+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[A-Za-z_][A-Za-z_0-9]*|[-+*/(),]/gy;
    const tokens = [];
    for (let cursor = 0; cursor < expr.length; cursor = pattern.lastIndex) {
      const match = pattern.exec(expr);
      if (!match) throw Error(`Unexpected character at position ${cursor + 1}.`);
      if (match[0].trim()) tokens.push(match[0]);
    }
    if (tokens.length > 200) throw Error("Formulas may contain at most 200 tokens.");
    let cursor = 0,
      reads = 0,
      low = Infinity,
      high = -Infinity;
    function expect(token) {
      if (tokens[cursor++] !== token) throw Error(`Expected '${token}'.`);
    }
    function arithmetic(op, left, right) {
      if (typeof left !== "number" || typeof right !== "number") return { op, left, right };
      const n =
        op === "add"
          ? left + right
          : op === "sub"
            ? left - right
            : op === "mul"
              ? left * right
              : left / right;
      if (!Number.isFinite(n)) throw Error("Constant arithmetic is undefined or too large.");
      return n;
    }
    function atom() {
      const t = tokens[cursor++];
      if (t === "+") return atom();
      if (t === "-") return arithmetic("mul", -1, atom());
      if (t === "(") {
        const result = sum();
        expect(")");
        return result;
      }
      if (t === "H") return h;
      if (t === "R") return r;
      if (t && /^[.0-9]/.test(t)) {
        const n = Number(t);
        if (!Number.isFinite(n)) throw Error("Use a finite number.");
        return n;
      }
      if (!readers.has(t))
        throw Error(`Expected a number, H, R or a price function; found '${t ?? "end of formula"}'.`);
      expect("(");
      const a = integer(sum(), "Hour offset", -maxOffset, maxOffset);
      let b = a,
        first = a,
        last = a;
      if (t !== "p") {
        expect(",");
        if (t === "tri" || t === "gauss") {
          b = integer(sum(), "Kernel radius", 0, 720);
          first -= b;
          last += b;
        } else {
          b = integer(sum(), "Ending hour offset", -maxOffset, maxOffset);
          last = b;
        }
      }
      expect(")");
      if (first > last || first < -maxOffset || last > maxOffset)
        throw Error("Invalid price window endpoints.");
      reads += last - first + 1;
      if (reads > 8192) throw Error("Reduce the number or width of windows in this formula.");
      low = Math.min(low, first);
      high = Math.max(high, last);
      return { op: t, a, b };
    }
    function product() {
      let result = atom();
      while (tokens[cursor] === "*" || tokens[cursor] === "/")
        result = arithmetic(operations.get(tokens[cursor++]), result, atom());
      return result;
    }
    function sum() {
      let result = product();
      while (tokens[cursor] === "+" || tokens[cursor] === "-")
        result = arithmetic(operations.get(tokens[cursor++]), result, product());
      return result;
    }
    const root = sum();
    if (cursor !== tokens.length)
      throw Error(`Unexpected '${tokens[cursor]}'. Check operators and parentheses.`);
    return { root, needsPresent: low > 0 || high < 0 };
  }

  function convert(data) {
    if (data?.version !== 1 || !Array.isArray(data.targets) || data.targets.length > 32) {
      throw Error("Choose a version 1 BTC Target Lab setup with up to 32 targets.");
    }
    if (!data.targets.length) throw Error("This Target Lab setup contains no targets to import.");
    const graph = { version: 1, name: "Imported Target Lab setup", nodes: [], outputs: [] };
    const memo = new Map(),
      depths = new Map(),
      rowAt = [],
      ids = new Set();
    function node(op, inputs, params = {}, name = "", unique = false) {
      const key = JSON.stringify([op, inputs, params]);
      if (!unique && memo.has(key)) return memo.get(key);
      if (graph.nodes.length >= 96)
        throw Error("This setup exceeds the native graph limit of 96 nodes. Import fewer targets together.");
      const id = "n" + (graph.nodes.length + 1);
      const depth = inputs.length ? 1 + Math.max(...inputs.map((input) => depths.get(input))) : 0;
      const y = (rowAt[depth] || 0) * 112;
      rowAt[depth] = (rowAt[depth] || 0) + 1;
      graph.nodes.push({ id, op, inputs, params, ...(name ? { name } : {}), x: depth * 240, y });
      depths.set(id, depth);
      if (!unique) memo.set(key, id);
      return id;
    }
    const price = node("source", [], { field: "close" }, "Hourly close");
    const shift = (id, offset) => (offset ? node("shift", [id], { bars: offset }) : id);
    function powerOfTwo(exp) {
      if (exp <= 39) return node("const", [], { value: 2 ** exp });
      const half = powerOfTwo(Math.floor(exp / 2));
      const square = node("mul", [half, half]);
      return exp % 2 ? node("scale", [square], { factor: 2 }) : square;
    }
    function constant(value) {
      if (Math.abs(value) <= 1e12) return node("const", [], { value });
      // IEEE multiplication by a power of two preserves the original significand exactly.
      const exponent = Math.min(1023, Math.floor(Math.log2(Math.abs(value))));
      return node("scale", [powerOfTwo(exponent)], { factor: value / 2 ** exponent });
    }
    function build(tree) {
      if (typeof tree === "number") return constant(tree);
      const { op, a, b, left, right } = tree;
      if (op === "p") return shift(price, a);
      if (op === "tri" || op === "gauss") {
        return shift(b ? node(op, [price], { radius: b }) : price, a);
      }
      if (op === "avg" || op === "min" || op === "max") {
        const window = b - a + 1;
        const params = op === "avg" ? { window, summation: "ordered" } : { window };
        // Aggregate at the right endpoint, then sample that endpoint at t + b.
        return shift(window === 1 ? price : node(op === "avg" ? "mean" : op, [price], params), b);
      }
      if (op === "mul") {
        if (typeof left === "number" && Math.abs(left) <= 1e12)
          return node("scale", [build(right)], { factor: left });
        if (typeof right === "number" && Math.abs(right) <= 1e12)
          return node("scale", [build(left)], { factor: right });
      }
      return node(op, [build(left), build(right)]);
    }
    for (const t of data.targets) {
      if (typeof t?.name !== "string" || !t.name.trim() || t.name.length > 60)
        throw Error("Each target needs a name of 1–60 characters.");
      if (typeof t.id !== "string" || !t.id || t.id.length > 120 || ids.has(t.id))
        throw Error("Each target needs a unique ID.");
      if (!Number.isFinite(t.band) || t.band < 0 || t.band > 100)
        throw Error("Use a neutral band between 0 and 100 percent.");
      ids.add(t.id);
      try {
        const ast = parse(t);
        let output = build(ast.root);
        // The original compiler required a continuous observed path back to the present,
        // including the current close, even for constants or strictly future/past reads.
        if (ast.needsPresent) output = node("where", [price, output, output], {}, "Require current close");
        if (graph.outputs.some((o) => o.node === output))
          output = node("scale", [output], { factor: 1 }, "", true);
        graph.outputs.push({ node: output, name: t.name.trim(), band: t.band, unit: "%" });
      } catch (error) {
        throw Error(`${t.name.trim()} — ${error.message}`);
      }
    }
    return graph;
  }

  if (typeof window !== "undefined") window.LegacyTargets = { convert };
  if (typeof module !== "undefined" && module.exports) module.exports = { convert };
})();
