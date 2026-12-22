// Points every repository of the build at the files that depfilter.py accepted.
//
// The build VM has no network: without this script Gradle would look for every
// dependency in its (empty) cache and fail. RELEASE_DEPS names the directory
// that depfilter.py wrote.

val deps = File(System.getenv("RELEASE_DEPS") ?: throw GradleException("RELEASE_DEPS is not set"))
val mavenMirror = deps.resolve("maven").toURI()

// Ivy repositories that the Kotlin Gradle plugin adds for its web tooling.
val ivyMirrors = mapOf(
    "https://nodejs.org/dist" to "nodejs",
    "https://github.com/yarnpkg/yarn/releases/download" to "yarn",
    "https://github.com/WebAssembly/binaryen/releases/download" to "binaryen",
).mapValues { (_, dir) -> deps.resolve("ivy").resolve(dir).toURI() }

fun redirect(repository: ArtifactRepository) {
    when (repository) {
        is MavenArtifactRepository -> {
            // Extra artifactUrls, if any, need no reset: Gradle looks at the base
            // URL first, and the build VM cannot reach the others.
            repository.setUrl(mavenMirror)
            // By default Gradle reads the .pom first and follows its marker to the
            // .module. verification-metadata.xml has no hash for such a .pom, so
            // the filter drops it: look for the .module first.
            // https://docs.gradle.org/current/userguide/supported_metadata_formats.html#sec:supported-metadata-sources
            repository.metadataSources {
                gradleMetadata()
                mavenPom()
            }
        }
        is IvyArtifactRepository -> {
            val mirror = ivyMirrors[repository.url.toString().trimEnd('/')]
            if (mirror == null) {
                logger.warn("release-build: no mirror for Ivy repository ${repository.name} (${repository.url})")
            } else {
                repository.setUrl(mirror)
            }
        }
        // Plugin resolution wraps the pluginManagement repositories, which are already redirected.
        else -> if (!repository.name.startsWith("__plugin_repository__")) {
            logger.warn("release-build: no mirror for repository ${repository.name}")
        }
    }
}

gradle.beforeSettings {
    buildscript.repositories.all { redirect(this) }
    pluginManagement.repositories.all { redirect(this) }
    dependencyResolutionManagement.repositories.all { redirect(this) }
}

gradle.allprojects {
    buildscript.repositories.all { redirect(this) }
    repositories.all { redirect(this) }
}
