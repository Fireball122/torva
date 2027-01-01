plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.torva.checkers"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.torva.checkers"
        minSdk = 26
        targetSdk = 34
        versionCode = 11
        versionName = "1.10"
        // Empty: the app looks for the server on the home network, then asks. -PtorvaUrl=http://host:8765/ builds one in.
        buildConfigField("String", "TORVA_HTTP_URL", "\"${findProperty("torvaUrl") ?: ""}\"")
    }

    // One key for every published build, or displays refuse the update. Without TORVA_KEYSTORE: your own debug key.
    signingConfigs {
        getByName("debug") {
            System.getenv("TORVA_KEYSTORE")?.let {
                storeFile = file(it)
                storePassword = System.getenv("TORVA_KEYSTORE_PASSWORD")
                keyAlias = "torva"
                keyPassword = System.getenv("TORVA_KEYSTORE_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    buildFeatures {
        buildConfig = true
    }
    sourceSets["main"].java.srcDir("../shared/src/main/kotlin")
    sourceSets["test"].java.srcDir("src/test/kotlin")
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")

    testImplementation("junit:junit:4.13.2")
}
