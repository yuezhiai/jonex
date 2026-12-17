package local.jonex.lab;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonParser;
import org.semanticweb.HermiT.ReasonerFactory;
import org.semanticweb.owlapi.apibinding.OWLManager;
import com.clarkparsia.owlapi.explanation.DefaultExplanationGenerator;
import org.semanticweb.owlapi.formats.FunctionalSyntaxDocumentFormat;
import org.semanticweb.owlapi.formats.TurtleDocumentFormat;
import org.semanticweb.owlapi.model.*;
import org.semanticweb.owlapi.reasoner.InferenceType;
import org.semanticweb.owlapi.reasoner.NodeSet;
import org.semanticweb.owlapi.reasoner.OWLReasoner;
import org.semanticweb.owlapi.reasoner.OWLReasonerFactory;

import java.io.File;
import java.io.FileWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.*;

/**
 * HermiT runner. Loads one or more ontologies into a single merged ontology,
 * runs consistency/classification/realization, and emits JSON.
 *
 * 来源：`reasoner-lab/runners/hermit-runner`（2026-10-28 实验台），引入
 * `jonex-reasoner` 时做了两处**刻意的**改动：
 *
 * 1. **输出全 IRI**：实验台为可读性做了短名缩短，但缓存要求全 IRI
 *    （短名跨命名空间会碰撞）。`shortName()` 现在直接返回 IRI。
 * 2. **新增 `--entailment-queries=path`**：批量回答 `sub ⊑ sup`，供激活门禁的
 *    抽样差分使用。查询文件是 JSON 数组：`[["<sub>","<sup>"], ...]`。
 *
 * CLI:
 *   --out=path                 write JSON to file (default stdout)
 *   --label=name               label in output
 *   --stats-only               skip per-individual assertion enumeration
 *   --max-pairs=N              cap inferred subclass pairs (default 5000)
 *   --no-pairs-truncate        disable the subclass-pair cap (cache builds)
 *   --no-assertion-truncate    disable the 20k cap on class/object/data assertions
 *   --entailment-queries=path  batch subclass-entailment queries (JSON)
 *   --to-turtle                convert the loaded ontology to Turtle (no reasoning)
 *   --explain-sub=IRI          subclass axiom to explain (with --explain-sup)
 *   --explain-sup=IRI          superclass of the axiom to explain
 *   --explain-individual=IRI   individual to explain (with --explain-class)
 *   --explain-class=IRI        class to explain
 *   --explain-inconsistency    explain owl:Thing subClassOf owl:Nothing
 *   files...                   TTL/RDF/OWL files
 */
public class HermitRunner {

    // 仅用于 explanation 渲染（`shorten`）；缓存输出走 `shortName` 的全 IRI。
    static final String P_HWFIN = "http://jonex.local/onto/hwfin#";
    static final String P_FAMILY = "http://jonex.local/onto/family#";

    public static void main(String[] args) throws Exception {
        Map<String, String> opts = new LinkedHashMap<>();
        List<String> files = new ArrayList<>();
        for (String a : args) {
            if (a.startsWith("--")) {
                int i = a.indexOf('=');
                if (i > 0) opts.put(a.substring(2, i), a.substring(i + 1));
                else opts.put(a.substring(2), "true");
            } else {
                files.add(a);
            }
        }
        boolean statsOnly = opts.containsKey("stats-only");
        boolean noAssertionTruncate = opts.containsKey("no-assertion-truncate");
        int maxPairs = opts.containsKey("no-pairs-truncate")
                ? Integer.MAX_VALUE
                : Integer.parseInt(opts.getOrDefault("max-pairs", "5000"));

        OWLOntologyManager manager = OWLManager.createOWLOntologyManager();
        OWLOntology merged = manager.createOntology(IRI.create("urn:lab:hermit:merged"));
        OWLDataFactory df = manager.getOWLDataFactory();

        long t0 = System.nanoTime();
        for (String f : files) {
            OWLOntology o = manager.loadOntologyFromOntologyDocument(new File(f));
            manager.addAxioms(merged, o.getAxioms());
        }
        long loadMs = msSince(t0);

        if (opts.containsKey("to-turtle")) {
            String out = opts.get("out");
            if (out == null) throw new IllegalArgumentException("--to-turtle 需要 --out=path");
            manager.saveOntology(merged, new TurtleDocumentFormat(), IRI.create(new File(out).toURI()));
            return;
        }

        // Konclude 只吃 OWL 文件（OFN/RDFXML/OWLXML），TTL 需要先转换。
        if (opts.containsKey("to-ofn")) {
            String out = opts.get("out");
            if (out == null) throw new IllegalArgumentException("--to-ofn 需要 --out=path");
            manager.saveOntology(merged, new FunctionalSyntaxDocumentFormat(), IRI.create(new File(out).toURI()));
            // 可选：把规模统计写给调用方（Konclude 自己不给 counts）。
            String statsOut = opts.get("stats-out");
            if (statsOut != null && !statsOut.isEmpty()) {
                Map<String, Object> stats = new LinkedHashMap<>();
                stats.put("class_count", merged.getClassesInSignature().size());
                stats.put("axiom_count", merged.getAxiomCount());
                stats.put(
                        "rule_count",
                        merged.getAxioms(AxiomType.SWRL_RULE).size());
                int emptyRules = 0;
                for (SWRLRule rule : merged.getAxioms(AxiomType.SWRL_RULE)) {
                    if (rule.getBody().isEmpty() && rule.getHead().isEmpty()) {
                        emptyRules++;
                    }
                }
                stats.put("empty_rule_count", emptyRules);
                try (FileWriter w = new FileWriter(statsOut)) {
                    w.write(new Gson().toJson(stats));
                }
            }
            return;
        }

        OWLReasonerFactory rf = new ReasonerFactory();
        OWLReasoner reasoner = rf.createReasoner(merged);
        long t1 = System.nanoTime();
        List<String> precomputeErrors = new ArrayList<>();
        try {
            reasoner.precomputeInferences(
                    InferenceType.CLASS_HIERARCHY,
                    InferenceType.CLASS_ASSERTIONS,
                    InferenceType.OBJECT_PROPERTY_ASSERTIONS,
                    InferenceType.DATA_PROPERTY_ASSERTIONS);
        } catch (Throwable e) {
            precomputeErrors.add(e.getClass().getSimpleName() + ": " + e.getMessage());
            try {
                reasoner.precomputeInferences(InferenceType.CLASS_HIERARCHY, InferenceType.CLASS_ASSERTIONS);
            } catch (Throwable e2) {
                precomputeErrors.add("fallback: " + e2.getClass().getSimpleName() + ": " + e2.getMessage());
            }
        }
        long precomputeMs = msSince(t1);

        long t2 = System.nanoTime();
        boolean consistent = reasoner.isConsistent();
        long consistencyMs = msSince(t2);

        List<String> unsat = new ArrayList<>();
        if (consistent) {
            try {
                for (OWLClass c : reasoner.getUnsatisfiableClasses().getEntitiesMinusBottom()) {
                    unsat.add(shortName(c));
                }
            } catch (Throwable e) {
                precomputeErrors.add("unsat: " + e.getMessage());
            }
        }

        // 抽样差分模式：批量回答 sub ⊑ sup，不枚举 pairs/assertions。
        String queryFile = opts.get("entailment-queries");
        if (queryFile != null) {
            List<Object> results = new ArrayList<>();
            List<String> queryErrors = new ArrayList<>();
            List<String[]> queries = readQueries(new File(queryFile));
            for (String[] q : queries) {
                try {
                    OWLClass sub = df.getOWLClass(IRI.create(q[0]));
                    OWLClass sup = df.getOWLClass(IRI.create(q[1]));
                    // 不一致本体 ex falso 蕴含一切；门禁会因 consistent=false 先拦截，
                    // 这里返回 false 只为避免 isEntailed 在不一致本体上抛异常。
                    results.add(consistent && reasoner.isEntailed(
                            df.getOWLSubClassOfAxiom(sub, sup)));
                } catch (Throwable e) {
                    queryErrors.add(e.getClass().getSimpleName() + ": " + e.getMessage());
                    results.add(false);
                }
            }
            Map<String, Object> out = new LinkedHashMap<>();
            out.put("engine", "hermit");
            out.put("engine_version", "1.4.5.519");
            out.put("consistent", consistent);
            out.put("query_count", queries.size());
            out.put("entailment_results", results);
            out.put("entailment_errors", queryErrors);
            Map<String, Object> timings = new LinkedHashMap<>();
            timings.put("load_ms", loadMs);
            timings.put("precompute_ms", precomputeMs);
            timings.put("consistency_ms", consistencyMs);
            timings.put("total_ms", loadMs + precomputeMs + consistencyMs);
            out.put("timings_ms", timings);
            reasoner.dispose();
            emit(out, opts.get("out"));
            return;
        }

        List<String[]> subclassPairs = new ArrayList<>();
        List<Map<String, Object>> classAssertions = new ArrayList<>();
        List<Map<String, Object>> objectAssertions = new ArrayList<>();
        List<Map<String, Object>> dataAssertions = new ArrayList<>();
        int subclassTotal = 0;
        boolean subclassTruncated = false;

        if (consistent) {
            long t3 = System.nanoTime();
            for (OWLClass c : sortedClasses(merged)) {
                try {
                    // direct=true：缓存只存 direct-edge taxonomy（传递闭包由查询侧算）。
                    // direct=false 会返回全部祖先，写进缓存会让 Plan 的闭包重复展开。
                    NodeSet<OWLClass> supers = reasoner.getSuperClasses(c, true);
                    for (OWLClass s : supers.getFlattened()) {
                        if (s.isOWLThing() || s.equals(c) || !merged.containsClassInSignature(s.getIRI())) continue;
                        subclassPairs.add(new String[]{shortName(c), shortName(s)});
                    }
                } catch (Throwable e) {
                    precomputeErrors.add("super(" + shortName(c) + "): " + e.getMessage());
                }
            }
            if (!statsOnly) {
                for (OWLNamedIndividual ind : sortedIndividuals(merged)) {
                    Set<OWLClass> asserted = new HashSet<>();
                    for (OWLClassAssertionAxiom ax : merged.getClassAssertionAxioms(ind)) {
                        if (ax.getClassExpression().isNamed()) asserted.add(ax.getClassExpression().asOWLClass());
                    }
                    try {
                        for (OWLClass t : reasoner.getTypes(ind, false).getFlattened()) {
                            if (t.isOWLThing() || !merged.containsClassInSignature(t.getIRI())) continue;
                            Map<String, Object> row = new LinkedHashMap<>();
                            row.put("individual", shortName(ind));
                            row.put("class", shortName(t));
                            row.put("asserted", asserted.contains(t));
                            classAssertions.add(row);
                        }
                    } catch (Throwable e) {
                        precomputeErrors.add("types(" + shortName(ind) + "): " + e.getMessage());
                    }
                    for (OWLObjectProperty p : sortedObjectProperties(merged)) {
                        try {
                            for (OWLNamedIndividual v : reasoner.getObjectPropertyValues(ind, p).getFlattened()) {
                                Map<String, Object> row = new LinkedHashMap<>();
                                row.put("subject", shortName(ind));
                                row.put("property", shortName(p));
                                row.put("object", shortName(v));
                                row.put("asserted", merged.containsAxiom(df.getOWLObjectPropertyAssertionAxiom(p, ind, v)));
                                objectAssertions.add(row);
                            }
                        } catch (Throwable ignored) {
                        }
                    }
                    for (OWLDataProperty p : sortedDataProperties(merged)) {
                        try {
                            for (OWLLiteral v : reasoner.getDataPropertyValues(ind, p)) {
                                Map<String, Object> row = new LinkedHashMap<>();
                                row.put("subject", shortName(ind));
                                row.put("property", shortName(p));
                                row.put("value", v.getLiteral());
                                row.put("datatype", v.getDatatype().toString());
                                dataAssertions.add(row);
                            }
                        } catch (Throwable ignored) {
                        }
                    }
                }
            }
            // keep output bounded for large runs; cache builds can disable it
            subclassTotal = subclassPairs.size();
            subclassTruncated = subclassTotal > maxPairs;
            if (subclassTruncated) {
                subclassPairs = new ArrayList<>(subclassPairs.subList(0, maxPairs));
            }
            if (!noAssertionTruncate && classAssertions.size() > 20000)
                classAssertions = new ArrayList<>(classAssertions.subList(0, 20000));
            if (!noAssertionTruncate && objectAssertions.size() > 20000)
                objectAssertions = new ArrayList<>(objectAssertions.subList(0, 20000));
            if (!noAssertionTruncate && dataAssertions.size() > 20000)
                dataAssertions = new ArrayList<>(dataAssertions.subList(0, 20000));
        }

        Map<String, Object> out = new LinkedHashMap<>();
        out.put("engine", "hermit");
        out.put("engine_version", "1.4.5.519");
        // 排除 owl:Thing / owl:Nothing：它们只要在公理里出现就进 signature，
        // 会把类数量抬高（limits 与版本行都用这个数）。
        int classCount = 0;
        for (OWLClass c : merged.getClassesInSignature()) {
            if (!c.isOWLThing() && !c.isOWLNothing()) classCount++;
        }
        out.put("class_count", classCount);
        out.put("axiom_count", merged.getAxiomCount());
        // 规则数：TTL 里 SWRL 结构写错时 OWL API 会生成空规则
        // （DLSafeRule(Body()Head())），调用方据此判定「规则被静默丢弃」。
        int ruleCount = merged.getAxioms(AxiomType.SWRL_RULE).size();
        int emptyRuleCount = 0;
        for (SWRLRule rule : merged.getAxioms(AxiomType.SWRL_RULE)) {
            if (rule.getBody().isEmpty() && rule.getHead().isEmpty()) {
                emptyRuleCount++;
            }
        }
        out.put("rule_count", ruleCount);
        out.put("empty_rule_count", emptyRuleCount);
        out.put("label", opts.getOrDefault("label", ""));
        out.put("files", files);
        out.put("consistent", consistent);
        out.put("unsatisfiable_classes", unsat);
        out.put("precompute_errors", precomputeErrors);
        out.put("subclass_pairs_total", subclassTotal);
        out.put("subclass_pairs_truncated", subclassTruncated);
        out.put("counts", counts(subclassPairs, classAssertions, objectAssertions, dataAssertions));
        out.put("inferred_subclass_pairs", subclassPairs);
        out.put("inferred_class_assertions", classAssertions);
        out.put("inferred_object_assertions", objectAssertions);
        out.put("inferred_data_assertions", dataAssertions);

        Map<String, Object> just = maybeExplain(opts, manager, rf, merged, reasoner, df, consistent);
        if (just != null) out.put("justification", just);

        Map<String, Object> timings = new LinkedHashMap<>();
        timings.put("load_ms", loadMs);
        timings.put("precompute_ms", precomputeMs);
        timings.put("consistency_ms", consistencyMs);
        timings.put("total_ms", loadMs + precomputeMs + consistencyMs);
        out.put("timings_ms", timings);
        out.put("heap_used_mb", heapUsedMb());

        reasoner.dispose();
        emit(out, opts.get("out"));
    }

    static Map<String, Object> maybeExplain(Map<String, String> opts, OWLOntologyManager manager,
                                            OWLReasonerFactory rf, OWLOntology merged,
                                            OWLReasoner reasoner, OWLDataFactory df, boolean consistent) {
        try {
            if (opts.containsKey("explain-inconsistency") && !consistent) {
                List<OWLAxiom> justification = justifyInconsistency(manager, rf, merged);
                List<String> rendered = new ArrayList<>();
                for (OWLAxiom ax : justification) {
                    String r = renderAxiom(ax);
                    if (r != null) rendered.add(r);
                }
                Collections.sort(rendered);
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("target", "InconsistentOntology");
                m.put("method", "deletion-based black-box justification");
                m.put("checks", justificationChecks);
                m.put("axioms", rendered);
                return m;
            }
            if (opts.containsKey("explain-sub") && opts.containsKey("explain-sup")) {
                // 调用方传绝对 IRI；不要再走实验台的短名前缀补全。
                OWLClass sub = df.getOWLClass(IRI.create(opts.get("explain-sub")));
                OWLClass sup = df.getOWLClass(IRI.create(opts.get("explain-sup")));
                OWLAxiom ax = df.getOWLSubClassOfAxiom(sub, sup);
                boolean entails = consistent && reasoner.isEntailed(ax);
                List<String> rendered = new ArrayList<>();
                if (entails) {
                    DefaultExplanationGenerator gen = new DefaultExplanationGenerator(manager, rf, merged, reasoner, null);
                    for (OWLAxiom explanationAxiom : gen.getExplanation(ax)) {
                        String r = renderAxiom(explanationAxiom);
                        if (r != null) rendered.add(r);
                    }
                    Collections.sort(rendered);
                }
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("target", sub.toString() + " ⊑ " + sup.toString());
                m.put("method", "DefaultExplanationGenerator (black-box)");
                m.put("entails", entails);
                m.put("axioms", rendered);
                return m;
            }
            if (opts.containsKey("explain-individual") && opts.containsKey("explain-class")) {
                DefaultExplanationGenerator gen = new DefaultExplanationGenerator(manager, rf, merged, reasoner, null);
                OWLNamedIndividual ind = df.getOWLNamedIndividual(IRI.create(fullIri(opts.get("explain-individual"))));
                OWLClass cls = df.getOWLClass(IRI.create(fullIri(opts.get("explain-class"))));
                OWLAxiom ax = df.getOWLClassAssertionAxiom(cls, ind);
                Set<OWLAxiom> explanation = gen.getExplanation(ax);
                List<String> rendered = new ArrayList<>();
                for (OWLAxiom a : explanation) {
                    String r = renderAxiom(a);
                    if (r != null) rendered.add(r);
                }
                Collections.sort(rendered);
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("target", renderAxiom(ax));
                m.put("method", "DefaultExplanationGenerator (black-box)");
                m.put("axioms", rendered);
                return m;
            }
            return null;
        } catch (Throwable e) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
            return m;
        }
    }

    static int justificationChecks = 0;

    /**
     * Deletion-based black-box justification for an inconsistent ontology.
     * Starts from all logical axioms, tries to remove each one; if the remainder
     * is still inconsistent the axiom is not needed. Works with any OWLReasonerFactory.
     */
    static List<OWLAxiom> justifyInconsistency(OWLOntologyManager manager, OWLReasonerFactory rf,
                                               OWLOntology merged) throws Exception {
        List<OWLAxiom> declarations = new ArrayList<>();
        List<OWLAxiom> candidates = new ArrayList<>();
        for (OWLAxiom ax : merged.getAxioms()) {
            if (ax.isOfType(AxiomType.DECLARATION)) declarations.add(ax);
            else if (ax.isLogicalAxiom()) candidates.add(ax);
        }
        List<OWLAxiom> keep = new ArrayList<>(candidates);
        justificationChecks = 0;
        for (OWLAxiom ax : candidates) {
            if (!keep.contains(ax)) continue;
            List<OWLAxiom> trial = new ArrayList<>(keep);
            trial.remove(ax);
            List<OWLAxiom> all = new ArrayList<>(declarations);
            all.addAll(trial);
            if (!isConsistent(manager, rf, all)) {
                keep = trial;
            }
            justificationChecks++;
            if (justificationChecks > 300) break;
        }
        return keep;
    }

    static boolean isConsistent(OWLOntologyManager manager, OWLReasonerFactory rf, List<OWLAxiom> axioms) {
        OWLOntology o = null;
        OWLReasoner r = null;
        try {
            o = manager.createOntology(IRI.create("urn:lab:trial:" + UUID.randomUUID()));
            manager.addAxioms(o, axioms);
            r = rf.createReasoner(o);
            return r.isConsistent();
        } catch (Throwable e) {
            // A reasoning error is not evidence of consistency; treat as inconsistent
            // so the axiom stays in the justification.
            return false;
        } finally {
            if (r != null) r.dispose();
            if (o != null) manager.removeOntology(o);
        }
    }

    static Map<String, Object> counts(List<?> a, List<?> b, List<?> c, List<?> d) {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("subclass_pairs", a.size());
        m.put("class_assertions", b.size());
        m.put("object_assertions", c.size());
        m.put("data_assertions", d.size());
        return m;
    }

    static List<OWLClass> sortedClasses(OWLOntology o) {
        List<OWLClass> l = new ArrayList<>(o.getClassesInSignature());
        l.sort(Comparator.comparing(HermitRunner::shortName));
        return l;
    }

    static List<OWLNamedIndividual> sortedIndividuals(OWLOntology o) {
        List<OWLNamedIndividual> l = new ArrayList<>(o.getIndividualsInSignature());
        l.sort(Comparator.comparing(HermitRunner::shortName));
        return l;
    }

    static List<OWLObjectProperty> sortedObjectProperties(OWLOntology o) {
        List<OWLObjectProperty> l = new ArrayList<>(o.getObjectPropertiesInSignature());
        l.sort(Comparator.comparing(HermitRunner::shortName));
        return l;
    }

    static List<OWLDataProperty> sortedDataProperties(OWLOntology o) {
        List<OWLDataProperty> l = new ArrayList<>(o.getDataPropertiesInSignature());
        l.sort(Comparator.comparing(HermitRunner::shortName));
        return l;
    }

    static String shortName(OWLObject o) {
        // 全 IRI：缓存与抽样差分跨命名空间，短名会碰撞（缓存方案 §4.4）。
        if (o instanceof OWLEntity) return ((OWLEntity) o).getIRI().toString();
        return o.toString();
    }

    static List<String[]> readQueries(File file) throws Exception {
        String text = new String(
                Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8);
        List<String[]> out = new ArrayList<>();
        JsonArray array = JsonParser.parseString(text).getAsJsonArray();
        for (JsonElement element : array) {
            JsonArray pair = element.getAsJsonArray();
            out.add(new String[]{pair.get(0).getAsString(), pair.get(1).getAsString()});
        }
        return out;
    }

    static String shorten(String iri) {
        if (iri.startsWith(P_HWFIN)) return ":" + iri.substring(P_HWFIN.length());
        if (iri.startsWith(P_FAMILY)) return "family:" + iri.substring(P_FAMILY.length());
        int i = Math.max(iri.lastIndexOf('#'), iri.lastIndexOf('/'));
        return i >= 0 && i < iri.length() - 1 ? iri.substring(i + 1) : iri;
    }

    static String fullIri(String s) {
        if (s.contains("://")) return s;
        if (s.startsWith("family:")) return P_FAMILY + s.substring("family:".length());
        if (s.startsWith(":")) return P_HWFIN + s.substring(1);
        return P_HWFIN + s;
    }

    static String renderAxiom(OWLAxiom ax) {
        if (ax instanceof OWLClassAssertionAxiom) {
            OWLClassAssertionAxiom a = (OWLClassAssertionAxiom) ax;
            return "Type(" + shortName(a.getIndividual()) + ", " + shortName(a.getClassExpression()) + ")";
        }
        if (ax instanceof OWLObjectPropertyAssertionAxiom) {
            OWLObjectPropertyAssertionAxiom a = (OWLObjectPropertyAssertionAxiom) ax;
            return shortName(a.getProperty()) + "(" + shortName(a.getSubject()) + ", " + shortName(a.getObject()) + ")";
        }
        if (ax instanceof OWLDataPropertyAssertionAxiom) {
            OWLDataPropertyAssertionAxiom a = (OWLDataPropertyAssertionAxiom) ax;
            return shortName(a.getProperty()) + "(" + shortName(a.getSubject()) + ", " + a.getObject().getLiteral() + ")";
        }
        if (ax instanceof OWLSubClassOfAxiom) {
            OWLSubClassOfAxiom a = (OWLSubClassOfAxiom) ax;
            return "SubClassOf(" + shortName(a.getSubClass()) + ", " + shortName(a.getSuperClass()) + ")";
        }
        if (ax instanceof OWLDisjointClassesAxiom) {
            OWLDisjointClassesAxiom a = (OWLDisjointClassesAxiom) ax;
            List<String> parts = new ArrayList<>();
            for (OWLClassExpression c : a.getClassExpressions()) parts.add(shortName(c));
            return "Disjoint(" + String.join(", ", parts) + ")";
        }
        if (ax instanceof OWLFunctionalObjectPropertyAxiom) {
            return "Functional(" + shortName(((OWLFunctionalObjectPropertyAxiom) ax).getProperty()) + ")";
        }
        if (ax instanceof OWLFunctionalDataPropertyAxiom) {
            return "FunctionalData(" + shortName(((OWLFunctionalDataPropertyAxiom) ax).getProperty()) + ")";
        }
        if (ax instanceof OWLDifferentIndividualsAxiom) {
            OWLDifferentIndividualsAxiom a = (OWLDifferentIndividualsAxiom) ax;
            List<String> parts = new ArrayList<>();
            for (OWLIndividual i : a.getIndividuals()) parts.add(i instanceof OWLEntity ? shortName((OWLEntity) i) : shorten(i.toString()));
            return "Different(" + String.join(", ", parts) + ")";
        }
        if (ax instanceof OWLDeclarationAxiom) return null;
        return ax.getAxiomType().getName() + " " + ax;
    }

    static long msSince(long t0) {
        return (System.nanoTime() - t0) / 1_000_000L;
    }

    static long heapUsedMb() {
        System.gc();
        try { Thread.sleep(120); } catch (InterruptedException ignored) { }
        return (Runtime.getRuntime().totalMemory() - Runtime.getRuntime().freeMemory()) / (1024 * 1024);
    }

    static void emit(Map<String, Object> out, String path) throws Exception {
        Gson gson = new GsonBuilder().setPrettyPrinting().disableHtmlEscaping().create();
        String json = gson.toJson(out);
        if (path != null && !path.isEmpty()) {
            try (FileWriter w = new FileWriter(path)) { w.write(json); }
            System.out.println("wrote " + path);
        } else {
            System.out.println(json);
        }
    }
}
