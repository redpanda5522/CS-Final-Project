# ------------------------------------------------------
# Note: Training Data files are not included in this 
# repository due to CCF & HIPAA privacy restrictions.
# ------------------------------------------------------
import os
import glob
import re
import warnings

import joblib
import numpy as np
import pandas as pd

from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import StandardScaler
from sklearn.decomposition import PCA

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import seaborn as sns


# --------------------------------------------------
# Configuration
# --------------------------------------------------

DATA_DIR = "Sites"
OUTPUT_DIR = "output"

# Each .txt file represents ONE patient.
# Expected format: whitespace-separated columns, with the header on row 1.
EXPECTED_COLUMNS = [
    "Session",
    "ChannelID",
    "SiteIndex",
    "X",
    "Y",
    "Z",
    "DurationTime",
    "AverageForce",
    "MaxTemperature",
    "MaxPower",
    "BaseImpedance",
    "ImpedanceDrop",
    "FTI",
    "RFIndex",
    "TagIndexStatus",
]

# Values used by the source data to represent unavailable measurements.
MISSING_SENTINELS = [-10000, -10000.0]

# Measurements summarized across all ablation sites for each patient.
CONTINUOUS_COLUMNS = [
    "X", "Y", "Z",
    "DurationTime",
    "AverageForce",
    "MaxTemperature",
    "MaxPower",
    "BaseImpedance",
    "ImpedanceDrop",
    "FTI",
    "RFIndex",
]

# These columns are identifiers/status fields, not continuous measurements.
IDENTIFIER_COLUMNS = ["Session", "ChannelID", "SiteIndex"]
STATUS_COLUMN = "TagIndexStatus"


# --------------------------------------------------
# 1. Load patient files
# --------------------------------------------------

def load_files(directory):
    """Load one whitespace-delimited file per patient."""
    patient_files = {}

    files = sorted(glob.glob(os.path.join(directory, "*.txt")))

    for file_path in files:
        filename = os.path.basename(file_path)

        try:
            # The new file format has a header row, so do NOT use skiprows=1.
            df = pd.read_csv(
                file_path,
                sep=r"\s+",
                header=0,
                engine="python",
            )

            # Normalize column names in case the files contain extra spaces.
            df.columns = [str(col).strip() for col in df.columns]

            missing_columns = [
                col for col in EXPECTED_COLUMNS if col not in df.columns
            ]
            if missing_columns:
                warnings.warn(
                    f"Skipping {filename}: missing columns {missing_columns}"
                )
                continue

            # Keep the expected columns and preserve their intended order.
            df = df[EXPECTED_COLUMNS].copy()

            # Convert measurement and identifier columns to numeric.
            for col in EXPECTED_COLUMNS:
                df[col] = pd.to_numeric(df[col], errors="coerce")

            # Replace sentinel values with NaN.
            df = df.replace(MISSING_SENTINELS, np.nan)

            # A row without a session or site index cannot be reliably
            # associated with a patient's ablation-site records.
            df = df.dropna(subset=["Session", "SiteIndex"])

            if df.empty:
                warnings.warn(f"Skipping {filename}: no usable rows.")
                continue

            patient_files[filename] = df

        except Exception as exc:
            warnings.warn(f"Could not read {filename}: {exc}")

    return patient_files


# --------------------------------------------------
# 2. Feature extraction: one feature row per patient
# --------------------------------------------------

def add_distribution_features(features, prefix, values):
    """Add descriptive statistics for a numeric series."""
    values = pd.to_numeric(values, errors="coerce").dropna()

    if values.empty:
        # Keep a consistent feature schema even if a column is all missing.
        for stat in ["mean", "std", "min", "max", "median"]:
            features[f"{prefix}_{stat}"] = np.nan
        return

    features[f"{prefix}_mean"] = values.mean()
    features[f"{prefix}_std"] = values.std()
    features[f"{prefix}_min"] = values.min()
    features[f"{prefix}_max"] = values.max()
    features[f"{prefix}_median"] = values.median()


def extract_patient_features(patient_files):
    """
    Aggregate all ablation sites and sessions into one row per patient.

    Site-level statistics describe the patient's overall ablation profile.
    Session-level statistics describe variation between that patient's
    sessions, without treating sessions as separate patients.
    """
    all_features = []

    for filename, df in patient_files.items():
        features = {"filename": filename}

        # Basic patient-level counts.
        features["num_sites"] = len(df)
        features["num_sessions"] = df["Session"].nunique()
        features["num_channels"] = df["ChannelID"].nunique()

        # Overall statistics across all sites for each measurement.
        for col in CONTINUOUS_COLUMNS:
            add_distribution_features(features, col, df[col])

        all_features.append(features)

    return pd.DataFrame(all_features)


# --------------------------------------------------
# 3. Main clustering pipeline
# --------------------------------------------------

if __name__ == "__main__":
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    patient_files = load_files(DATA_DIR)

    print(f"\nTotal patient files loaded: {len(patient_files)}")

    feature_df = extract_patient_features(patient_files)

    if feature_df.empty:
        raise ValueError(
            f"No usable patient files found in '{DATA_DIR}'. "
            "Check the folder and file format."
        )

    print("\nPatient-level feature matrix:")
    print("Shape:", feature_df.shape)
    print(feature_df.head())

    feature_df.to_csv(
        os.path.join(OUTPUT_DIR, "patient_features.csv"),
        index=False,
    )

    # Keep patient filenames separately; do not use them as model features.
    filenames = feature_df["filename"].reset_index(drop=True)

    X = feature_df.drop(columns=["filename"]).copy()

    # Replace infinities and remove features that are entirely missing.
    X = X.replace([np.inf, -np.inf], np.nan)
    X = X.dropna(axis=1, how="all")

    # Remove constant columns: they provide no information for clustering.
    nunique = X.nunique(dropna=True)
    X = X.loc[:, nunique > 1]

    if X.shape[1] < 2:
        raise ValueError(
            "Fewer than two usable, non-constant patient-level features remain."
        )

    if len(X) < 3:
        raise ValueError(
            "At least 3 patients are needed for KMeans clustering "
            "and silhouette-based model selection."
        )

    # Median imputation and standardization.
    imputer = SimpleImputer(strategy="median")
    X_imputed = imputer.fit_transform(X)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X_imputed)

    print("\nClustering matrix:", X_scaled.shape)
    print("Number of patients:", len(X_scaled))
    print("Number of features:", X.shape[1])

    # --------------------------------------------------
    # 4. Find the best number of clusters
    # --------------------------------------------------

    best_model = None
    best_score = -1
    best_k = None

    n_patients = len(X_scaled)

    # k must be smaller than the number of patients for silhouette scoring.
    for k in range(2, min(11, n_patients)):
        model = KMeans(
            n_clusters=k,
            random_state=42,
            n_init=20,
        )

        clusters = model.fit_predict(X_scaled)

        if len(np.unique(clusters)) < 2:
            continue

        score = silhouette_score(X_scaled, clusters)

        print(f"K={k}, Silhouette Score={score:.4f}")

        if score > best_score:
            best_score = score
            best_model = model
            best_k = k

    if best_model is None:
        raise ValueError("Could not find a valid clustering configuration.")

    print("\nBest number of clusters:", best_k)
    print("Best silhouette score:", best_score)

    # --------------------------------------------------
    # 5. Calculate overall feature contributions
    # --------------------------------------------------

    labels = best_model.labels_

    # Calculate overall mean of each standardized feature
    overall_mean = X_scaled.mean(axis=0)

    # Calculate between-cluster variation for each feature
    between_cluster_ss = np.zeros(X_scaled.shape[1])

    for cluster in range(best_k):

        cluster_mask = labels == cluster
        cluster_size = cluster_mask.sum()

        cluster_mean = X_scaled[cluster_mask].mean(axis=0)

        between_cluster_ss += (
            cluster_size *
            (cluster_mean - overall_mean) ** 2
        )

    # Calculate percentage contribution of each feature
    total_contribution = between_cluster_ss.sum()

    if total_contribution > 0:
        contribution_pct = (
            between_cluster_ss / total_contribution * 100
        )
    else:
        contribution_pct = np.zeros_like(between_cluster_ss)

    # Create feature contribution dataframe
    contribution_df = pd.DataFrame({
        "Feature": X.columns,
        "Between_Cluster_SS": between_cluster_ss,
        "Contribution_%": contribution_pct
    })

    contribution_df = contribution_df.sort_values(
        "Contribution_%",
        ascending=False
    )

    # Display results
    print("\nOverall Feature Contributions to Clustering:")
    print(contribution_df.to_string(index=False))

    # Save results
    contribution_df.to_csv(
        os.path.join(OUTPUT_DIR, "global_feature_contributions.csv"),
        index=False
    )

    # --------------------------------------------------
    # Visualize top 15 contributing features
    # --------------------------------------------------

    top_features = contribution_df.head(15).sort_values(
        "Contribution_%"
    )

    plt.figure(figsize=(10, 7))

    sns.barplot(
        data=top_features,
        x="Contribution_%",
        y="Feature"
    )

    plt.title("Top Features Driving Patient Clustering")
    plt.xlabel("Contribution (%)")
    plt.ylabel("Feature")

    plt.tight_layout()

    plt.savefig(
        os.path.join(OUTPUT_DIR, "global_feature_contributions.png"),
        dpi=300,
        bbox_inches="tight"
    )

    plt.close()
    # --------------------------------------------------
    # 6. Save patient clustering results
    # --------------------------------------------------

    results = pd.DataFrame({
        "filename": filenames,
        "cluster": labels,
    })

    print("\nPatient clusters:")
    print(results.sort_values(["cluster", "filename"]).to_string(index=False))

    results.to_csv(
        os.path.join(OUTPUT_DIR, "patient_clusters.csv"),
        index=False,
    )

    # --------------------------------------------------
    # 7. PCA visualization
    # --------------------------------------------------

    pca = PCA(n_components=2)
    X_pca = pca.fit_transform(X_scaled)

    plot_df = pd.DataFrame({
        "PC1": X_pca[:, 0],
        "PC2": X_pca[:, 1],
        "Class": np.where(labels == 1, "Normal", "Abnormal"),
        "Patient": filenames,
    })

    plt.figure(figsize=(12, 8))

    sns.scatterplot(
        data=plot_df,
        x="PC1",
        y="PC2",
        hue="Class",
        hue_order=["Normal", "Abnormal"],
        palette="viridis",
        s=90,
    )

    plt.legend(title="Class", fontsize=24, title_fontsize=24, markerscale=1.5)

    plt.title("Patient Clusters Using PCA", fontsize=28, fontweight="bold")
    plt.xlabel("PC1", fontsize=24, fontweight="bold")
    plt.ylabel("PC2", fontsize=24, fontweight="bold")
    plt.tight_layout()

    plt.savefig(
        os.path.join(OUTPUT_DIR, "patient_clusters_pca.png"),
        dpi=300,
        bbox_inches="tight",
    )
    plt.close()

    print(
        "\nTotal PCA explained variance:",
        pca.explained_variance_ratio_.sum(),
    )

    print(f"\nAnalysis complete. Results saved in '{OUTPUT_DIR}/'.")

    # --------------------------------------------------
    # 8. Save trained models
    # --------------------------------------------------

    model_artifacts = {
        "imputer": imputer,
        "scaler": scaler,
        "kmeans": best_model,
        "pca": pca,

        # Save feature information for future predictions
        "feature_columns": X.columns.tolist(),
        "X_scaled": X_scaled
    }

    joblib.dump(
        model_artifacts,
        os.path.join(OUTPUT_DIR, "clustering_models.joblib")
    )

    print("\nModels saved successfully!")