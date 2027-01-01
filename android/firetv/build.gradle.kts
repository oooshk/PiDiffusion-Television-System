plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "org.retrotvstation.viewer"
    compileSdk = 35

    defaultConfig {
        applicationId = "org.retrotvstation.viewer"
        // 22 is Fire OS 5, the oldest Fire Stick still in use.
        minSdk = 22
        targetSdk = 34
        // Bump on every build worth installing (see android/README.md).
        versionCode = 5
        versionName = "1.4"
    }

    sourceSets["main"].java.srcDir("../shared/java")

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    // Media3 marks most of what a live stream needs as "unstable API".
    lint {
        disable += "UnsafeOptInUsageError"
    }
}

dependencies {
    // Android's own MediaPlayer will not play an MP4 that never ends.
    implementation("androidx.media3:media3-exoplayer:1.5.1")
}
