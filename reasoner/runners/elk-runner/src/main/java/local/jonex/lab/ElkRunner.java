package local.jonex.lab;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import org.semanticweb.elk.owlapi.ElkReasonerFactory;
import org.semanticweb.owlapi.apibinding.OWLManager;
import org.semanticweb.owlapi.model.*;
import org.semanticweb.owlapi.reasoner.InferenceType;
import org.semanticweb.owlapi.reasoner.NodeSet;
import org.semanticweb.owlapi.reasoner.OWLReasoner;
import org.semanticweb.owlapi.reasoner.OWLReasonerFactory;

import java.io.File;
import java.io.FileReader;
import java.io.FileWriter;
import java.util.*;

/**
 * ELK 0.6.0 runner（Jonex reasoner 子进程契约）。
 *
 * 与 reasoner-lab 版本的区别（见 README）：
 *  - 输出**全 IRI**（缓存跨命名空间不碰撞）；
 *  - 支持 `--entailment-queries=path`（激活差分 oracle）；
 *  - 等价类成员不作为对方的父类（避免假环）；
 *  - 补齐 `class_count` / `axiom_count`。
 *
 * ELK 只支持 OWL 2 EL：范围外的公理会被忽略（stderr 有 warning），
 * 因此本 runner 的 `complete` 由 Python 侧按 precompute_errors 判定。
 */
public class ElkRunner {

    static final String OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing";
    static final String OWL_THING = "http://www.w3.org/2002/07/owl#Thing";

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

        OWLOntologyManager manager = OWLManager.createOWLOntologyManager();
        OWLOntology merged = manager.createOntology(IRI.create("urn:jonex:elk:merged"));
        OWLDataFactory df = manager.getOWLDataFactory();

        long t0 = System.nanoTime();
        for (String f : files) {
            OWLOntology o = manager.loadOntologyFromOntologyDocument(new File(f));
            manager.addAxioms(merged, o.getAxioms());
        }
        long loadMs = msSince(t0);

        OWLReasonerFactory rf = new ElkReasonerFactory();
        OWLReasoner reasoner = rf.createReasoner(merged);
        long t1 = System.nanoTime();
        List<String> precomputeErrors = new ArrayList<>();
        try {
            reasoner.precomputeInferences(
                    InferenceType.CLASS_HIERARCHY,
                    InferenceType.CLASS_ASSERTIONS,
                    InferenceType.OBJECT_PROPERTY_ASSERTIONS);
        } catch (Throwable e) {
            precomputeErrors.add(e.getClass().getSimpleName() + ": " + e.getMessage());
        }
        long precomputeMs = msSince(t1);

        long t2 = System.nanoTime();
        boolean consistent = reasoner.isConsistent();
        long consistencyMs = msSince(t2);

        List<String> unsat = new ArrayList<>();
        if (consistent) {
            try {
                for (OWLClass c : reasoner.getUnsatisfiableClasses().getEntitiesMinusBottom()) {
                    unsat.add(iri(c));
                }
            } catch (Throwable e) {
                precomputeErrors.add("unsat: " + e.getMessage());
            }
        }

        List<String[]> subclassPairs = new ArrayList<>();
        List<Map<String, Object>> classAssertions = new ArrayList<>();

        if (consistent) {
            for (OWLClass c : sortedClasses(merged)) {
                try {
                    Set<OWLClass> equivalents = reasoner
                            .getEquivalentClasses(c)
                            .getEntitiesMinusBottom();
                    for (OWLClass s : reasoner.getSuperClasses(c, false).getFlattened()) {
                        if (s.isOWLThing() || s.equals(c)) continue;
                        if (equivalents.contains(s)) continue;
                        subclassPairs.add(new String[]{iri(c), iri(s)});
                    }
                } catch (Throwable e) {
                    precomputeErrors.add("super(" + iri(c) + "): " + e.getMessage());
                }
            }
            if (!statsOnly) {
                for (OWLNamedIndividual ind : sortedIndividuals(merged)) {
                    Set<OWLClass> asserted = new HashSet<>();
                    for (OWLClassAssertionAxiom ax : merged.getClassAssertionAxioms(ind)) {
                        if (ax.getClassExpression().isNamed()) {
                            asserted.add(ax.getClassExpression().asOWLClass());
                        }
                    }
                    try {
                        for (OWLClass t : reasoner.getTypes(ind, false).getFlattened()) {
                            if (t.isOWLThing()) continue;
                            Map<String, Object> row = new LinkedHashMap<>();
                            row.put("individual", iri(ind));
                            row.put("class", iri(t));
                            row.put("asserted", asserted.contains(t));
                            classAssertions.add(row);
                        }
                    } catch (Throwable e) {
                        precomputeErrors.add("types(" + iri(ind) + "): " + e.getMessage());
                    }
                }
            }
        }

        List<Boolean> entailmentResults = new ArrayList<>();
        List<String> entailmentErrors = new ArrayList<>();
        String queriesPath = opts.get("entailment-queries");
        if (queriesPath != null && !queriesPath.isEmpty()) {
            Gson gson = new Gson();
            String[][ ] queries;
            try (FileReader reader = new FileReader(queriesPath)) {
                queries = gson.fromJson(reader, String[][].class);
            }
            for (String[] pair : queries) {
                try {
                    OWLClass sub = df.getOWLClass(IRI.create(pair[0]));
                    OWLClass sup = df.getOWLClass(IRI.create(pair[1]));
                    entailmentResults.add(reasoner.isEntailed(
                            df.getOWLSubClassOfAxiom(sub, sup)));
                } catch (Throwable e) {
                    entailmentResults.add(false);
                    entailmentErrors.add(iriShort(pair[0]) + " ⊑ " + iriShort(pair[1])
                            + ": " + e.getClass().getSimpleName() + ": " + e.getMessage());
                }
            }
        }

        Map<String, Object> out = new LinkedHashMap<>();
        out.put("engine", "elk");
        out.put("engine_version", "0.6.0");
        out.put("label", opts.getOrDefault("label", ""));
        out.put("files", files);
        out.put("consistent", consistent);
        out.put("unsatisfiable_classes", unsat);
        out.put("precompute_errors", precomputeErrors);
        out.put("class_count", merged.getClassesInSignature().size());
        out.put("axiom_count", merged.getAxiomCount());
        out.put("subclass_pairs_truncated", false);
        out.put("counts", counts(subclassPairs, classAssertions));
        out.put("inferred_subclass_pairs", subclassPairs);
        out.put("inferred_class_assertions", classAssertions);
        out.put("entailment_results", entailmentResults);
        out.put("entailment_errors", entailmentErrors);
        out.put("justification", Map.of(
                "target", "unsupported",
                "method", "none",
                "axioms", List.of(),
                "note", "ELK does not compute justifications"));
        out.put("unsupported_note",
                "ELK ignores axioms outside OWL 2 EL; check stderr for warnings.");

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

    static Map<String, Object> counts(List<?> pairs, List<?> assertions) {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("subclass_pairs", pairs.size());
        m.put("class_assertions", assertions.size());
        return m;
    }

    static List<OWLClass> sortedClasses(OWLOntology o) {
        List<OWLClass> l = new ArrayList<>(o.getClassesInSignature());
        l.sort(Comparator.comparing(ElkRunner::iri));
        return l;
    }

    static List<OWLNamedIndividual> sortedIndividuals(OWLOntology o) {
        List<OWLNamedIndividual> l = new ArrayList<>(o.getIndividualsInSignature());
        l.sort(Comparator.comparing(ElkRunner::iri));
        return l;
    }

    static String iri(OWLObject o) {
        return (o instanceof OWLEntity) ? ((OWLEntity) o).getIRI().toString() : o.toString();
    }

    static String iriShort(String value) {
        int i = Math.max(value.lastIndexOf('#'), value.lastIndexOf('/'));
        return i >= 0 && i < value.length() - 1 ? value.substring(i + 1) : value;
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
