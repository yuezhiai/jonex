package ai.jonex.openllet;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonParser;
import openllet.owlapi.OpenlletReasoner;
import openllet.owlapi.OpenlletReasonerFactory;
import org.semanticweb.owlapi.apibinding.OWLManager;
import org.semanticweb.owlapi.formats.TurtleDocumentFormat;
import org.semanticweb.owlapi.model.IRI;
import org.semanticweb.owlapi.model.OWLClass;
import org.semanticweb.owlapi.model.OWLClassAssertionAxiom;
import org.semanticweb.owlapi.model.OWLDataFactory;
import org.semanticweb.owlapi.model.OWLEntity;
import org.semanticweb.owlapi.model.OWLNamedIndividual;
import org.semanticweb.owlapi.model.OWLOntology;
import org.semanticweb.owlapi.model.OWLOntologyManager;
import org.semanticweb.owlapi.reasoner.InferenceType;
import org.semanticweb.owlapi.reasoner.NodeSet;

import java.io.File;
import java.io.FileWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Openllet runner（AGPL-3.0，独立进程）。
 *
 * <p>加载一个 TBox（TTL/RDF/OWL），用 Openllet 2.6.5 做一致性/分类，输出与
 * HermiT runner 同形的 JSON，供 {@code reasoner-openllet} 服务经 HTTP 暴露给
 * 主 reasoner。Openllet 类库只在本进程内使用；主 reasoner 不链接它。
 *
 * <p>许可与源码/构建步骤见同目录 {@code LICENSE}、{@code README.md}。
 *
 * <p>CLI：
 * <pre>
 *   --out=path                 write JSON to file (default stdout)
 *   --to-turtle                convert the loaded ontology to Turtle (no reasoning)
 *   --format=ttl|ofn|rdfxml    echoed only; OWL API infers from extension
 *   --whitelist-version=ver    echoed for audit / drift detection
 *   --queries=path             batch subclass-entailment queries (JSON)
 *   --max-pairs=N              cap taxonomy edges (default 200000)
 *   files...                   TTL/RDF/OWL files
 * </pre>
 */
public class OpenlletRunner {

    static final String ENGINE = "openllet";
    static final String VERSION = "2.6.5";
    static final int DEFAULT_MAX_PAIRS = 200_000;

    public static void main(String[] args) throws Exception {
        Map<String, String> opts = new LinkedHashMap<>();
        List<String> files = new ArrayList<>();
        for (String arg : args) {
            if (arg.startsWith("--")) {
                int split = arg.indexOf('=');
                if (split > 0) {
                    opts.put(arg.substring(2, split), arg.substring(split + 1));
                } else {
                    opts.put(arg.substring(2), "true");
                }
            } else {
                files.add(arg);
            }
        }
        if (files.isEmpty()) {
            System.err.println("usage: java -jar openllet-runner.jar --out=out.json [--queries=q.json] input.ttl");
            System.exit(2);
        }

        long started = System.nanoTime();
        OWLOntologyManager manager = OWLManager.createOWLOntologyManager();
        OWLOntology merged = manager.createOntology(IRI.create("urn:jonex:openllet:merged"));
        OWLDataFactory df = manager.getOWLDataFactory();
        for (String file : files) {
            OWLOntology ontology = manager.loadOntologyFromOntologyDocument(new File(file));
            manager.addAxioms(merged, ontology.getAxioms());
        }
        long loadMs = msSince(started);

        // 供服务端做 SWRL 写法校验：任意输入格式 → Turtle（不做推理）。
        if (opts.containsKey("to-turtle")) {
            String out = opts.get("out");
            if (out == null) {
                System.err.println("--to-turtle requires --out=path");
                System.exit(2);
            }
            manager.saveOntology(
                    merged,
                    new TurtleDocumentFormat(),
                    IRI.create(new File(out).toURI()));
            return;
        }

        List<String> errors = new ArrayList<>();
        OpenlletReasonerFactory reasonerFactory = new OpenlletReasonerFactory();
        OpenlletReasoner reasoner = reasonerFactory.createReasoner(merged);

        long precomputeStart = System.nanoTime();
        try {
            reasoner.precomputeInferences(
                    InferenceType.CLASS_HIERARCHY,
                    InferenceType.CLASS_ASSERTIONS);
        } catch (Throwable error) {
            errors.add(error.getClass().getSimpleName() + ": " + error.getMessage());
        }
        long precomputeMs = msSince(precomputeStart);

        boolean consistent = reasoner.isConsistent();

        List<String> unsatisfiable = new ArrayList<>();
        if (consistent) {
            try {
                for (OWLClass cls : reasoner.getUnsatisfiableClasses().getEntitiesMinusBottom()) {
                    unsatisfiable.add(iri(cls));
                }
            } catch (Throwable error) {
                errors.add("unsat: " + error.getClass().getSimpleName() + ": " + error.getMessage());
            }
        }

        int maxPairs = DEFAULT_MAX_PAIRS;
        String maxPairsOpt = opts.get("max-pairs");
        if (maxPairsOpt != null && !maxPairsOpt.isEmpty()) {
            try {
                maxPairs = Integer.parseInt(maxPairsOpt);
            } catch (NumberFormatException ignored) {
                maxPairs = DEFAULT_MAX_PAIRS;
            }
        }

        List<String[]> subclassPairs = new ArrayList<>();
        boolean truncated = false;
        if (consistent) {
            outer:
            for (OWLClass cls : sortedClasses(merged)) {
                try {
                    // direct=true：与 HermiT runner 一致，只输出 direct-edge。
                    NodeSet<OWLClass> supers = reasoner.getSuperClasses(cls, true);
                    for (OWLClass sup : supers.getFlattened()) {
                        if (sup.isOWLThing() || sup.isOWLNothing()
                                || sup.equals(cls)
                                || !merged.containsClassInSignature(sup.getIRI())) {
                            continue;
                        }
                        if (subclassPairs.size() >= maxPairs) {
                            truncated = true;
                            break outer;
                        }
                        subclassPairs.add(new String[]{iri(cls), iri(sup)});
                    }
                } catch (Throwable error) {
                    errors.add("super(" + iri(cls) + "): "
                            + error.getClass().getSimpleName() + ": " + error.getMessage());
                }
            }
        }

        // ABox realization：v1 TBox 通常没有个体；保留输出以兼容后续阶段。
        List<Map<String, Object>> classAssertions = new ArrayList<>();
        if (consistent) {
            for (OWLNamedIndividual individual : sortedIndividuals(merged)) {
                Set<OWLClass> asserted = new HashSet<>();
                for (OWLClassAssertionAxiom axiom : merged.getClassAssertionAxioms(individual)) {
                    if (axiom.getClassExpression().isNamed()) {
                        asserted.add(axiom.getClassExpression().asOWLClass());
                    }
                }
                try {
                    for (OWLClass type : reasoner.getTypes(individual, false).getFlattened()) {
                        if (type.isOWLThing() || type.isOWLNothing()
                                || !merged.containsClassInSignature(type.getIRI())) {
                            continue;
                        }
                        Map<String, Object> row = new LinkedHashMap<>();
                        row.put("individual", iri(individual));
                        row.put("class", iri(type));
                        row.put("asserted", asserted.contains(type));
                        classAssertions.add(row);
                    }
                } catch (Throwable error) {
                    errors.add("types(" + iri(individual) + "): "
                            + error.getClass().getSimpleName() + ": " + error.getMessage());
                }
            }
        }

        List<Boolean> queryResults = null;
        List<String> queryErrors = new ArrayList<>();
        String queryFile = opts.get("queries");
        if (queryFile != null) {
            queryResults = new ArrayList<>();
            for (String[] query : readQueries(new File(queryFile))) {
                try {
                    OWLClass sub = df.getOWLClass(IRI.create(query[0]));
                    OWLClass sup = df.getOWLClass(IRI.create(query[1]));
                    // 不一致本体 ex falso 蕴含一切；门禁会先按 consistent=false 拦截。
                    queryResults.add(consistent
                            && reasoner.isEntailed(df.getOWLSubClassOfAxiom(sub, sup)));
                } catch (Throwable error) {
                    queryErrors.add(error.getClass().getSimpleName() + ": " + error.getMessage());
                    queryResults.add(false);
                }
            }
        }

        int classCount = 0;
        for (OWLClass cls : merged.getClassesInSignature()) {
            if (!cls.isOWLThing() && !cls.isOWLNothing()) {
                classCount++;
            }
        }

        long totalMs = msSince(started);
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("engine", ENGINE);
        out.put("engine_version", VERSION);
        out.put("builtin_whitelist_version", opts.getOrDefault("whitelist-version", ""));
        out.put("consistent", consistent);
        out.put("complete", consistent && !truncated && errors.isEmpty() && queryErrors.isEmpty());
        out.put("truncated", truncated);
        out.put("unsat_classes", unsatisfiable);
        out.put("subclass_pairs", subclassPairs);
        out.put("class_assertions", classAssertions);

        Map<String, Object> counts = new LinkedHashMap<>();
        counts.put("classes", classCount);
        counts.put("axioms", merged.getAxiomCount());
        counts.put("taxonomy_edges", subclassPairs.size());
        counts.put("unsat", unsatisfiable.size());
        out.put("counts", counts);
        out.put("errors", errors);

        if (queryResults != null) {
            out.put("query_results", queryResults);
            out.put("query_errors", queryErrors);
        }

        Map<String, Object> timings = new LinkedHashMap<>();
        timings.put("load_ms", loadMs);
        timings.put("precompute_ms", precomputeMs);
        timings.put("total_ms", totalMs);
        out.put("timings_ms", timings);
        out.put("elapsed_ms", totalMs);

        reasoner.dispose();
        emit(out, opts.get("out"));
    }

    static List<OWLClass> sortedClasses(OWLOntology ontology) {
        List<OWLClass> classes = new ArrayList<>(ontology.getClassesInSignature());
        classes.sort(Comparator.comparing(OpenlletRunner::iri));
        return classes;
    }

    static List<OWLNamedIndividual> sortedIndividuals(OWLOntology ontology) {
        List<OWLNamedIndividual> individuals =
                new ArrayList<>(ontology.getIndividualsInSignature());
        individuals.sort(Comparator.comparing(OpenlletRunner::iri));
        return individuals;
    }

    static String iri(OWLEntity entity) {
        return entity.getIRI().toString();
    }

    static List<String[]> readQueries(File file) throws Exception {
        String text = new String(
                Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8);
        List<String[]> queries = new ArrayList<>();
        JsonArray array = JsonParser.parseString(text).getAsJsonArray();
        for (JsonElement element : array) {
            JsonArray pair = element.getAsJsonArray();
            queries.add(new String[]{pair.get(0).getAsString(), pair.get(1).getAsString()});
        }
        return queries;
    }

    static long msSince(long started) {
        return (System.nanoTime() - started) / 1_000_000L;
    }

    static void emit(Map<String, Object> out, String path) throws Exception {
        Gson gson = new GsonBuilder().setPrettyPrinting().disableHtmlEscaping().create();
        String json = gson.toJson(out);
        if (path != null && !path.isEmpty()) {
            try (FileWriter writer = new FileWriter(path)) {
                writer.write(json);
            }
            System.out.println("wrote " + path);
        } else {
            System.out.println(json);
        }
    }
}
