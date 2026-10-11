import java.io.File
import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
}

val localProperties = Properties().apply {
    val file = rootProject.file("local.properties")
    if (file.isFile) {
        file.inputStream().use { stream ->
            load(stream)
        }
    }
}

val releaseSigningProperties = System.getenv("BUSISCOMING_SIGNING_PROPERTIES")
    ?.takeIf { it.isNotBlank() }
    ?.let { path ->
        val file = rootProject.file(path)
        require(file.isFile) { "Release signing configuration is unavailable." }
        Properties().apply {
            file.reader(Charsets.UTF_8).use { load(it) }
            listOf("storeFile", "storePassword", "keyAlias", "keyPassword").forEach { key ->
                require(!getProperty(key).isNullOrEmpty()) { "Missing release signing field: $key" }
            }
            val store = File(getProperty("storeFile"))
            setProperty("storeFile", if (store.isAbsolute) store.path else file.parentFile.resolve(store.path).path)
        }
    }

fun String.asBuildConfigString(): String {
    return "\"" + replace("\\", "\\\\").replace("\"", "\\\"") + "\""
}

android {
    namespace = "com.golink.busiscoming"
    compileSdk {
        version = release(36) {
            minorApiLevel = 1
        }
    }

    defaultConfig {
        applicationId = "com.golink.busiscoming"
        minSdk = 25
        targetSdk = 36
        versionCode = 20
        versionName = "1.3.2"

        testInstrumentationRunner = "com.golink.busiscoming.BusIsComingTestRunner"
        buildConfigField(
            "String",
            "GOOGLE_GEOCODING_API_KEY",
            (
                localProperties.getProperty("GOOGLE_GEOCODING_API_KEY")
                    ?: System.getenv("GOOGLE_GEOCODING_API_KEY")
                    ?: ""
            ).asBuildConfigString()
        )
        manifestPlaceholders["GOOGLE_MAPS_API_KEY"] =
            localProperties.getProperty("GOOGLE_MAPS_API_KEY")
                ?: System.getenv("GOOGLE_MAPS_API_KEY")
                ?: ""
    }

    buildFeatures {
        buildConfig = true
    }

    signingConfigs {
        if (releaseSigningProperties != null) {
            create("localRelease") {
                storeFile = file(releaseSigningProperties.getProperty("storeFile"))
                storePassword = releaseSigningProperties.getProperty("storePassword")
                keyAlias = releaseSigningProperties.getProperty("keyAlias")
                keyPassword = releaseSigningProperties.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            if (releaseSigningProperties != null) {
                signingConfig = signingConfigs.getByName("localRelease")
            }
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }
}

dependencies {
    implementation(libs.androidx.appcompat)
    implementation(libs.androidx.core.ktx)
    implementation(libs.material)
    implementation(libs.androidx.recyclerview)
    implementation(libs.androidx.swiperefreshlayout)
    implementation(libs.androidx.fragment.ktx)
    implementation(libs.jsoup)
    implementation(libs.play.services.location)
    implementation(libs.play.services.maps)
    implementation(libs.play.app.update)
    implementation(libs.play.app.update.ktx)
    testImplementation(libs.junit)
    testImplementation(libs.json)
    androidTestImplementation(libs.androidx.test.core.ktx)
    androidTestImplementation(libs.androidx.espresso.core)
    androidTestImplementation(libs.androidx.junit)
    androidTestImplementation(libs.androidx.test.rules)
}
