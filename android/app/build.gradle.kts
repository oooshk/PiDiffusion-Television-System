plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "org.retrotvstation.remote"
    compileSdk = 35

    defaultConfig {
        applicationId = "org.retrotvstation.remote"
        // 26 (Android 8.0, 2017) is the floor for adaptive launcher icons,
        // which is what lets the icon be a vector rather than five PNGs at
        // five densities. Nothing this app does needs anything newer.
        minSdk = 26
        targetSdk = 35
        // Bump on every build worth installing — Android refuses to replace an
        // app with an equal or lower versionCode, and a "why has nothing
        // changed" is a nasty way to find that out.
        versionCode = 3
        versionName = "1.2"
    }

    buildTypes {
        // Debug is the one that gets installed: it is signed with the
        // auto-generated debug key, so it sideloads. A release build would
        // come out unsigned and Android would refuse it.
        release {
            isMinifyEnabled = false
        }
    }

    // Finding the station is shared with the Fire TV app.
    sourceSets["main"].java.srcDir("../shared/java")

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

// Deliberately no dependencies — not even appcompat. The whole app is a
// WebView, a settings screen and a subnet sweep; pulling in AndroidX would
// add minutes to every CI build and a support library's worth of surface to
// something with four screens' worth of code.
dependencies {
}
