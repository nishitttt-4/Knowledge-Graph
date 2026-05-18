import os
import psycopg2
import pandas as pd

def get_db_connection(user):
    """Return the database connection object with dynamic user."""
    db_params = {
        "dbname": "bst",
        "user": user,  # Using the passed user parameter
        "password": os.getenv("BST_DB_PASSWORD", ""),
        "host": os.getenv("BST_DB_HOST", "buyselltips.com"),
        "port": 6432
    }

    # ##################### LAMBDA #####################

    # db_params = {
    #     "dbname": "bst",
    #     "user": user,
    #     "password": os.getenv("BST_DB_PASSWORD", ""),
    #     "host": "10.10.10.20",
    #     "port": 6432
    # }

    # ##################### LAMBDA #####################
    return psycopg2.connect(**db_params)

def get_data(user , query):

    connection = get_db_connection(user)

    try:
        # Create a cursor to interact with the database
        cursor = connection.cursor()

        # Execute the query
        cursor.execute(query)

        # Fetch all results
        results = cursor.fetchall()

        # Print the results
        columns = [desc[0] for desc in cursor.description]

        # Create a pandas DataFrame
        df = pd.DataFrame(results, columns=columns)

        return df

    except Exception as e:
        print(f"Error: {e}")

    finally:
        connection.close()

def put_data(user, query , values):
    connection = get_db_connection(user)
    try:
        # Create a cursor object to execute the query
        cursor = connection.cursor()


        print(f"Executing query: {query} with values: {values}")  # Debugging line

        # Execute the query
        cursor.execute(query , values)

        # Commit the transaction
        connection.commit()

        # Close the cursor and connection
        print("🍾 Query executed successfully")

    except Exception as e:
        # Handle any errors
        connection.rollback()  # Rollback in case of an error
        print(f"An error occurred 💔: {e}")

    finally:
        cursor.close()
        connection.close()
