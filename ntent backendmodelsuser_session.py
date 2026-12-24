[1mdiff --git a/backend/api/routes/projects.py b/backend/api/routes/projects.py[m
[1mindex 8a8aecb..0c87ff2 100644[m
[1m--- a/backend/api/routes/projects.py[m
[1m+++ b/backend/api/routes/projects.py[m
[36m@@ -1,11 +1,17 @@[m
 [m
[31m-from fastapi import APIRouter, Depends, status[m
[31m-from sqlalchemy.ext.asyncio import AsyncSession[m
 import uuid[m
[32m+[m
[32m+[m[32mfrom fastapi import APIRouter, Depends, HTTPException, status[m
[32m+[m[32mfrom sqlalchemy.ext.asyncio import AsyncSession[m
[32m+[m
 from backend.api.dependencies import get_current_user[m
 from backend.database.connection import get_db[m
 from backend.models.user import User[m
[31m-from backend.schemas.project import ProjectCreate, ProjectResponse[m
[32m+[m[32mfrom backend.schemas.project import ([m
[32m+[m[32m    ProjectCreate,[m
[32m+[m[32m    ProjectUpdate,[m
[32m+[m[32m    ProjectResponse,[m
[32m+[m[32m)[m
 from backend.services.project_service import ([m
     create_project,[m
     get_user_projects,[m
[36m@@ -13,11 +19,6 @@[m [mfrom backend.services.project_service import ([m
     update_project,[m
     delete_project,[m
 )[m
[31m-from backend.schemas.project import ([m
[31m-    ProjectCreate,[m
[31m-    ProjectUpdate,[m
[31m-    ProjectResponse,[m
[31m-)[m
 [m
 router = APIRouter([m
     prefix="/api/v1/projects",[m
[36m@@ -35,9 +36,7 @@[m [masync def create_project_endpoint([m
     db: AsyncSession = Depends(get_db),[m
     current_user: User = Depends(get_current_user),[m
 ):[m
[31m-    """[m
[31m-    Create a project for the currently authenticated user.[m
[31m-    """[m
[32m+[m[32m    """Create a project owned by the authenticated user."""[m
 [m
     project = await create_project([m
         db=db,[m
[36m@@ -57,9 +56,7 @@[m [masync def get_user_projects_endpoint([m
     db: AsyncSession = Depends(get_db),[m
     current_user: User = Depends(get_current_user),[m
 ):[m
[31m-    """[m
[31m-    Retrieve projects owned by or shared with the current user.[m
[31m-    """[m
[32m+[m[32m    """Retrieve projects owned by or shared with the current user."""[m
 [m
     projects = await get_user_projects([m
         db=db,[m
[36m@@ -79,9 +76,7 @@[m [masync def get_project_by_id_endpoint([m
     db: AsyncSession = Depends(get_db),[m
     current_user: User = Depends(get_current_user),[m
 ):[m
[31m-    """[m
[31m-    Retrieve one project accessible to the current user.[m
[31m-    """[m
[32m+[m[32m    """Retrieve one project accessible to the current user."""[m
 [m
     project = await get_project_by_id([m
         db=db,[m
[36m@@ -90,8 +85,6 @@[m [masync def get_project_by_id_endpoint([m
     )[m
 [m
     if project is None:[m
[31m-        from fastapi import HTTPException[m
[31m-[m
         raise HTTPException([m
             status_code=status.HTTP_404_NOT_FOUND,[m
             detail="Project not found.",[m
[36m@@ -111,9 +104,7 @@[m [masync def update_project_endpoint([m
     db: AsyncSession = Depends(get_db),[m
     current_user: User = Depends(get_current_user),[m
 ):[m
[31m-    """[m
[31m-    Update a project if the user is its owner or an admin.[m
[31m-    """[m
[32m+[m[32m    """Update a project if the user is its owner or an admin."""[m
 [m
     try:[m
         project = await update_project([m
[36m@@ -126,7 +117,7 @@[m [masync def update_project_endpoint([m
         raise HTTPException([m
             status_code=status.HTTP_400_BAD_REQUEST,[m
             detail=str(error),[m
[31m-        )[m
[32m+[m[32m        ) from error[m
 [m
     if project is None:[m
         raise HTTPException([m
[36m@@ -146,9 +137,7 @@[m [masync def delete_project_endpoint([m
     db: AsyncSession = Depends(get_db),[m
     current_user: User = Depends(get_current_user),[m
 ):[m
[31m-    """[m
[31m-    Delete a project only if the current user is its owner.[m
[31m-    """[m
[32m+[m[32m    """Delete a project only if the current user is its owner."""[m
 [m
     deleted = await delete_project([m
         db=db,[m
[36m@@ -160,4 +149,4 @@[m [masync def delete_project_endpoint([m
         raise HTTPException([m
             status_code=status.HTTP_404_NOT_FOUND,[m
             detail="Project not found.",[m
[31m-        )[m
\ No newline at end of file[m
[32m+[m[32m        )[m
