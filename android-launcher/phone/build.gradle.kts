plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.torva.phone"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.torva.phone"
        minSdk = 29
        targetSdk = 34
        versionCode = 5
        versionName = "0.5"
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
    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

// The JVM tests run the wake-word models with the desktop ONNX Runtime; the Android AAR would clash with it.
configurations.matching { it.name.contains("UnitTest", ignoreCase = true) }.configureEach {
    exclude(group = "com.microsoft.onnxruntime", module = "onnxruntime-android")
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.19.2")
    implementation("androidx.car.app:app:1.4.0")
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.lifecycle:lifecycle-livedata:2.6.2")

    testImplementation("junit:junit:4.13.2")
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.19.2")
    testImplementation("org.json:json:20240303")
}
